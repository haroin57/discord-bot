"""Edit a bot-owned message, re-posting it when the target was deleted (#125).

Live UI (prose drafts, spinner, plan/scratch previews, tool notices) is a set
of messages the running turn keeps editing. If one of them is deleted
mid-turn — by a user, a moderator, or kanae's own bulk delete — every later
``edit`` fails with ``NotFound`` (10008 Unknown Message) and the content is
silently lost. ``edit_or_repost`` re-sends the same content as a new message
in that one case, and the caller swaps its reference to the returned message.

Only ``NotFound`` triggers a re-post. 403 / 429 / 5xx are treated as plain
failures (re-sending would spam or loop on a permission error) and always log
a WARNING with the request id and message id.
"""

from __future__ import annotations

import logging
from typing import Any

import discord

from services.correlation import get_request_id

log = logging.getLogger(__name__)

MAX_REPOSTS_PER_MESSAGE = 2


class RepostBudget:
    """Per-turn cap on re-posts of one logical message.

    A logical message is tracked by lineage: when message A is re-posted as
    B, B inherits A's count. Once a lineage has been re-posted ``limit``
    times it is abandoned — further edits of that message are skipped
    without an HTTP call, so a user who keeps deleting it wins and the logs
    get one WARNING instead of one per frame.

    One budget belongs to one running turn. Messages of finished turns are
    never handed to it, so they are never resurrected.
    """

    def __init__(self, limit: int = MAX_REPOSTS_PER_MESSAGE) -> None:
        self.limit = limit
        self._counts: dict[int, int] = {}
        self._abandoned: set[int] = set()

    @staticmethod
    def _key(message: Any) -> int | None:
        message_id = getattr(message, "id", None)
        return message_id if isinstance(message_id, int) else None

    def count(self, message: Any) -> int:
        key = self._key(message)
        return self._counts.get(key, 0) if key is not None else 0

    def exhausted(self, message: Any) -> bool:
        return self.count(message) >= self.limit

    def abandoned(self, message: Any) -> bool:
        key = self._key(message)
        return key is not None and key in self._abandoned

    def abandon(self, message: Any) -> None:
        key = self._key(message)
        if key is not None:
            self._abandoned.add(key)
            self._counts.pop(key, None)

    def charge(self, old: Any, new: Any) -> None:
        """``old`` was re-posted as ``new``: count one more re-post."""
        self._move(old, new, increment=1)

    def carry(self, old: Any, new: Any) -> None:
        """``old`` was moved to ``new`` (not deleted by anyone): keep its count."""
        self._move(old, new, increment=0)

    def _move(self, old: Any, new: Any, *, increment: int) -> None:
        old_key = self._key(old)
        new_key = self._key(new)
        count = self._counts.pop(old_key, 0) if old_key is not None else 0
        count += increment
        if new_key is not None and count:
            self._counts[new_key] = count


def _repost_kwargs(
    edit_kwargs: dict[str, Any], fallback_content: str | None
) -> dict[str, Any]:
    """Translate ``Message.edit`` kwargs into ``channel.send`` kwargs.

    ``attachments`` is edit-only, and the ``discord.File`` objects in it were
    already consumed (closed) by the failed edit, so they are dropped; the
    next frame of the caller re-attaches on the new message. An empty body is
    not sendable, hence ``fallback_content``.
    """
    send_kwargs = {k: v for k, v in edit_kwargs.items() if k != "attachments"}
    if not send_kwargs.get("content"):
        if fallback_content:
            send_kwargs["content"] = fallback_content
        else:
            send_kwargs.pop("content", None)
    return send_kwargs


async def edit_or_repost(
    msg: Any,
    *,
    channel: Any,
    budget: RepostBudget | None = None,
    label: str = "message",
    fallback_content: str | None = None,
    **kwargs: Any,
) -> Any:
    """Edit ``msg``; if it is gone (NotFound), re-send the content instead.

    Returns ``msg`` itself when the edit landed, the NEW message when it was
    re-posted (callers swap their reference; ``result is not msg`` tells them
    the position changed), and ``None`` when the content did not land.
    """
    rid = get_request_id()
    msg_id = getattr(msg, "id", None)
    if budget is not None and budget.abandoned(msg):
        return None
    try:
        await msg.edit(**kwargs)
        return msg
    except discord.errors.NotFound:
        pass
    except discord.errors.HTTPException as exc:
        log.warning(
            "[rid=%s] %s edit failed for %s (status=%s code=%s); not re-posting: %s",
            rid,
            label,
            msg_id,
            getattr(exc, "status", None),
            getattr(exc, "code", None),
            exc,
        )
        return None

    if budget is not None and budget.exhausted(msg):
        budget.abandon(msg)
        log.warning(
            "[rid=%s] %s %s gone (10008) again; re-post limit %d reached, giving up",
            rid,
            label,
            msg_id,
            budget.limit,
        )
        return None
    send_kwargs = _repost_kwargs(kwargs, fallback_content)
    if not send_kwargs.get("content") and not send_kwargs.get("embeds"):
        log.warning(
            "[rid=%s] %s %s gone (10008) and has no re-postable content",
            rid,
            label,
            msg_id,
        )
        return None
    try:
        new = await channel.send(**send_kwargs)
    except discord.errors.HTTPException as exc:
        log.warning(
            "[rid=%s] %s %s gone (10008); re-post failed (status=%s code=%s): %s",
            rid,
            label,
            msg_id,
            getattr(exc, "status", None),
            getattr(exc, "code", None),
            exc,
        )
        return None
    if budget is not None:
        budget.charge(msg, new)
    log.warning(
        "[rid=%s] edit target %s gone (10008), re-posted as %s (%s)",
        rid,
        msg_id,
        getattr(new, "id", None),
        label,
    )
    return new
