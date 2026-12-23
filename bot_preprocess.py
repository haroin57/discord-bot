"""on_message parallel pre-processing (P2-a).

Launches every context-gathering task for one incoming message and returns
the in-flight bundle as a ContextTasks. Awaiting/merging stays in bot.py —
the join order there is interleaved with attachment handling and prompt
assembly and is pinned by the characterization suite.

Collaborator *functions* (fetch/thread/link/mem0 search...) are passed in by
bot.py at call time rather than imported here: tests patch them as bot-module
attributes (patch("bot.fetch_thread_context") etc.), and call-time injection
means the patched object is what actually runs.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field, replace
from typing import Any, Callable

import discord

log = logging.getLogger(__name__)


@dataclass
class ContextTasks:
    """In-flight context-gathering tasks for one message.

    ``reply`` resolves to (context_str, ref_attachments, is_trusted);
    the string tasks resolve to prompt-ready blocks; the optional tasks are
    None when their gate (message length / admin / feature flag) was closed.
    """

    will_resume: bool
    reply: "asyncio.Task"
    thread: "asyncio.Task"
    links: "asyncio.Task"
    cross_thread: "asyncio.Task"
    mem0: "asyncio.Task | None"
    invest_kb: "asyncio.Task | None"
    history_search: "asyncio.Task | None"
    history_embed: "asyncio.Task | None"
    # ADR-0070: channel continuity is independent of ``will_resume`` (which
    # only selects the lean header now). The task resolves to a ChannelDelta
    # or None (feature off / non-admin / scan failure -> legacy behaviour).
    channel_delta: "asyncio.Task | None" = None
    channel_continuity: bool = False
    _reply_metadata: dict[str, int | None] = field(
        default_factory=dict,
        repr=False,
    )
    _close_task: "asyncio.Task | None" = field(
        default=None,
        init=False,
        repr=False,
    )
    _create_task: Callable[..., asyncio.Task] = field(
        default=asyncio.create_task,
        repr=False,
    )

    @property
    def reply_author_id(self) -> int | None:
        return self._reply_metadata.get("author_id")

    def all_tasks(self) -> list[asyncio.Task]:
        """Return every child task owned by this preprocessing fan-out."""
        return [
            task
            for task in (
                self.reply,
                self.thread,
                self.links,
                self.cross_thread,
                self.mem0,
                self.invest_kb,
                self.history_search,
                self.history_embed,
                self.channel_delta,
            )
            if task is not None
        ]

    async def _drain(self) -> None:
        tasks = self.all_tasks()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def close(self) -> None:
        """Cancel and await unfinished children, including on owner cancel."""
        if self._close_task is None:
            try:
                self._close_task = self._create_task(
                    self._drain(),
                    name="context-preprocess-close",
                )
            except RuntimeError:
                # Runtime shutdown has fenced new registrations. The current
                # active job is already being awaited by RuntimeResources, so
                # drain its children inline instead of creating a late task.
                await self._drain()
                return
        try:
            await asyncio.shield(self._close_task)
        except asyncio.CancelledError:
            await asyncio.shield(self._close_task)
            raise


def launch_context_tasks(
    *,
    bot,
    message: "discord.Message",
    prompt: str,
    raw_user_text: str,
    caller_is_admin: bool,
    mem0_user_id: str,
    sanitize,
    cap_text,
    get_session,
    is_session_fresh,
    fetch_thread_context,
    fetch_channel_context,
    resolve_message_links,
    resolve_channel_mention_contexts,
    search_memories_smart,
    should_use_memory_llm_mode,
    admin_user_ids,
    max_user_message_chars: int,
    mem0_min_query_length: int,
    mem0_smart_search: bool,
    mem0_recall_limit: int,
    mem0_recall_limit_restricted: int,
    mem0_history_search_enabled: bool,
    mem0_history_search_limit: int,
    mem0_history_embed_enabled: bool,
    mem0_history_embed_limit: int,
    will_resume_override: bool | None = None,
    create_task: Callable[..., asyncio.Task] | None = None,
    collect_channel_delta: Callable[..., Any] | None = None,
) -> ContextTasks:
    """Fire all pre-processing tasks for ``message`` in parallel."""
    is_thread = isinstance(message.channel, discord.Thread)
    reply_metadata: dict[str, int | None] = {"author_id": None}
    # If we expect to resume an existing session in this channel, use the
    # lean header and skip the legacy 40-message context. The messages posted
    # since the previous turn still arrive via the channel delta below
    # (ADR-0070), so this is a header/token decision, not a continuity one.
    # 機能1: resume 可否は
    # (channel, user) 単位で判定する。同一チャンネルに複数 admin がいても、
    # 相手のセッションを自分の resume 判定に使わない。
    if will_resume_override is None:
        will_resume = (
            caller_is_admin
            and get_session(message.channel.id, message.author.id) is not None
            and is_session_fresh(message.channel.id, message.author.id)
        )
    else:
        # Provider-owned session stores are authoritative for their own route.
        # In particular, a Codex app-server thread must not inherit Claude's
        # freshness decision or the channel transcript is replayed on every
        # native thread resume.
        will_resume = caller_is_admin and bool(will_resume_override)

    spawn = create_task or asyncio.create_task

    # ADR-0070: ``will_resume`` (TTL freshness) only chooses the lean header.
    # Channel continuity — the messages since the previous turn — is carried
    # on every admin turn regardless of the TTL. Inert when a privacy policy
    # is bound (that subsystem filters context rows itself).
    from services.work_context import current_conversation

    channel_continuity = bool(
        caller_is_admin
        and collect_channel_delta is not None
        and current_conversation.get() is None
    )
    # A provider-owned session store (Codex app-server: will_resume_override
    # is set) never replays the JSONL transcript. Starting such a thread cold,
    # the model has seen nothing yet, so it gets the legacy recent-messages
    # view (persisted as kind=initial) instead of a delta since a turn it
    # never saw.
    provider_cold_start = will_resume_override is not None and not will_resume

    async def _collect_channel_delta():
        delta = await collect_channel_delta(
            channel=message.channel,
            message=message,
            caller_is_admin=caller_is_admin,
            bot_user_id=getattr(getattr(bot, "user", None), "id", None),
        )
        if delta is not None and delta.has_transcript and provider_cold_start:
            return replace(delta, has_transcript=False)
        return delta

    channel_delta_task: "asyncio.Task | None" = None
    if channel_continuity:
        channel_delta_task = spawn(
            _collect_channel_delta(),
            name="context-channel-delta",
        )

    async def _fetch_reply():
        if not (message.reference and message.reference.message_id):
            return "", [], False
        if (
            getattr(message.reference, "type", None)
            == discord.MessageReferenceType.forward
        ):
            # Forwarded content is represented exclusively by
            # message_snapshots and is always rendered as untrusted context.
            # Resolving it as a reply would duplicate the content and could
            # assign trust from the referenced author.
            return "", [], False
        try:
            # Gateway reply payloads normally include referenced_message as
            # ``reference.resolved``. Use it before cache/REST so the same
            # metadata that admitted a reply ping also supplies its context.
            ref_msg = getattr(message.reference, "resolved", None)
            if not isinstance(ref_msg, discord.Message):
                ref_msg = message.reference.cached_message
            if ref_msg is None:
                ref_msg = await message.channel.fetch_message(
                    message.reference.message_id
                )
            reply_metadata["author_id"] = ref_msg.author.id
            # For non-admins, refuse to inline admin messages — they may
            # contain command output / secrets the attacker should not see.
            if not caller_is_admin and ref_msg.author.id in admin_user_ids:
                return "", [], False
            body = sanitize(
                cap_text(ref_msg.content or "(no text)", max_user_message_chars)
            )
            author = sanitize(ref_msg.author.display_name)
            # An admin replying to admin- or bot-authored content is trusted
            # context (own past instructions, kanae's prior output,
            # b0nchichi's messages). Place it OUTSIDE <untrusted_user_input>.
            # External authors stay inside.
            is_trusted = caller_is_admin and (
                (bot.user is not None and ref_msg.author.id == bot.user.id)
                or ref_msg.author.id in admin_user_ids
            )
            if is_trusted:
                ctx = (
                    f"<replied_to_trusted_message author={author!r}>\n"
                    f"{body}\n"
                    f"</replied_to_trusted_message>\n\n"
                )
            else:
                ctx = (
                    f"<replied_to_message author={author!r}>\n"
                    f"{body}\n"
                    f"</replied_to_message>\n\n"
                )
            return ctx, list(ref_msg.attachments), is_trusted
        except Exception as e:
            log.warning("Failed to fetch replied-to message: %s", e)
            reply_metadata["author_id"] = None
            return "", [], False

    async def _fetch_thread():
        if channel_delta_task is not None:
            # With a transcript, the delta replaces the legacy 40-message
            # context on the full path too (no duplication with the replay).
            try:
                delta = await channel_delta_task
            except Exception:
                delta = None
            if delta is not None and delta.has_transcript:
                return ""
        if will_resume:
            return ""
        bot_user_id = getattr(getattr(bot, "user", None), "id", None)
        if is_thread:
            return await fetch_thread_context(
                message.channel,
                message,
                caller_is_admin=caller_is_admin,
                bot_user_id=bot_user_id,
                admin_user_ids=admin_user_ids,
            )
        return await fetch_channel_context(
            message.channel,
            message,
            caller_is_admin=caller_is_admin,
            bot_user_id=bot_user_id,
            admin_user_ids=admin_user_ids,
        )

    reply_task = spawn(_fetch_reply(), name="context-reply")
    thread_task = spawn(_fetch_thread(), name="context-channel")
    link_task = spawn(
        resolve_message_links(
            bot, prompt, requester=message.author, caller_is_admin=caller_is_admin
        ),
        name="context-links",
    )
    # Cross-thread context from channel mentions (<#id>)
    cross_thread_task = spawn(
        resolve_channel_mention_contexts(
            bot,
            prompt,
            current_channel_id=message.channel.id,
            requester=message.author,
            caller_is_admin=caller_is_admin,
            bot_user_id=getattr(getattr(bot, "user", None), "id", None),
            admin_user_ids=admin_user_ids,
        ),
        name="context-cross-thread",
    )

    # Always recall Mem0 memories so Claude has long-term context, even on
    # resumed sessions. Skip only for very short messages (stickers, "はい",
    # "うん", etc.) where embedding search won't match.
    mem0_task: "asyncio.Task | None" = None
    invest_kb_task: "asyncio.Task | None" = None
    history_search_task: "asyncio.Task | None" = None
    history_embed_task: "asyncio.Task | None" = None
    if len(raw_user_text) >= mem0_min_query_length:
        mem0_llm_mode = should_use_memory_llm_mode(
            raw_user_text,
            enabled=mem0_smart_search,
        )
        # Admins always rewrite+rerank so a multi-fact topic (the 日経VI
        # strategy ≈ 6 memories) surfaces, not only on explicit recall asks;
        # the Haiku round-trip runs concurrently with prompt prep and is
        # dwarfed by the main response. They also get a wider recall window.
        # Non-admins keep the cheaper, narrower path.
        # MEM0_ADMIN_FORCE_LLM_MODE=false (#151) drops the admin override.
        from config import MEM0_ADMIN_FORCE_LLM_MODE

        if caller_is_admin and mem0_smart_search and MEM0_ADMIN_FORCE_LLM_MODE:
            mem0_llm_mode = True
        _recall_limit = (
            mem0_recall_limit if caller_is_admin else mem0_recall_limit_restricted
        )
        mem0_task = spawn(
            search_memories_smart(
                raw_user_text,
                mem0_user_id,
                limit=_recall_limit,
                rewrite=mem0_llm_mode,
                rerank=mem0_llm_mode,
                include_core=True,
                current_channel_id=str(message.channel.id),
            ),
            name="context-mem0",
        )

        # invest_kb recall — neutral long-form investment knowledge stored in
        # a separate LanceDB side-store. Gated by a cheap keyword check so
        # chitchat doesn't spend Haiku budget on rewrite/HyDE/rerank.
        # Admin-only: the KB itself is neutral but the recall latency would
        # slow down non-admin restricted calls for no benefit.
        if caller_is_admin:
            from config import (
                INVEST_KB_ENABLED,
                INVEST_KB_LIMIT,
                INVEST_KB_QUERY_GATE,
            )

            if INVEST_KB_ENABLED:
                from services.invest_kb import is_investment_query, search_invest_kb

                gate = INVEST_KB_QUERY_GATE
                if gate == "always" or (
                    gate == "auto" and is_investment_query(raw_user_text)
                ):
                    invest_kb_task = spawn(
                        search_invest_kb(raw_user_text, limit=INVEST_KB_LIMIT),
                        name="context-invest-kb",
                    )

        # Per-turn literal-keyword recall over this channel's raw JSONL
        # transcript — rescues exact terms (proper nouns mentioned once) that
        # Mem0 curation dropped. Admin-only: the transcript has no author id,
        # so surfacing it to a non-admin could leak admin lines.
        if caller_is_admin and mem0_history_search_enabled:
            from services.mem0 import history_index

            history_search_task = spawn(
                asyncio.to_thread(
                    history_index.search_history,
                    raw_user_text,
                    message.channel.id,
                    mem0_history_search_limit,
                ),
                name="context-history-search",
            )

        # Phase 5: semantic (vector) recall over the same raw transcript, run
        # in parallel and merged with the keyword hits downstream. Self-gated
        # (default OFF), admin-only (transcript may hold other admins' lines).
        if caller_is_admin and mem0_history_embed_enabled:
            from services.mem0 import history_embed

            history_embed_task = spawn(
                asyncio.to_thread(
                    history_embed.search_semantic,
                    raw_user_text,
                    message.channel.id,
                    mem0_history_embed_limit,
                ),
                name="context-history-embed",
            )

    return ContextTasks(
        will_resume=will_resume,
        reply=reply_task,
        thread=thread_task,
        links=link_task,
        cross_thread=cross_thread_task,
        mem0=mem0_task,
        invest_kb=invest_kb_task,
        history_search=history_search_task,
        history_embed=history_embed_task,
        channel_delta=channel_delta_task,
        channel_continuity=channel_continuity,
        _reply_metadata=reply_metadata,
        _create_task=spawn,
    )
