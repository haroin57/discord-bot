"""Provider invocation and Discord callback wiring for one model turn."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Callable


log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ModelConfig:
    scratchpad_stream_enabled: bool
    plan_stream_enabled: bool
    math_presentation_mode: str
    deliberation_router_enabled: bool
    spinner_mode: str
    admin_user_ids: set[int]


@dataclass(frozen=True)
class ModelDeps:
    live_renderer: Any
    track_task: Callable[..., Any]
    split_message: Callable[[str], list[str]]
    speaker_label: Callable[[int], str]
    provider_label: Callable[[str], str]
    call_with_tools: Callable[..., Any]
    register_renderer: Callable[[Any], None] | None = None
    delivery_callback: Callable[[Any], Any] | None = None


@dataclass(frozen=True)
class ModelInput:
    bot: Any
    message: Any
    status: Any
    job: Any
    prompt: str
    sessions: Any
    provider: str
    caller_is_admin: bool
    is_thread: bool
    raw_user_text: str
    image_paths: list[str]
    text_attachments: list[tuple[str, str]]
    arbitrary_attachments: list[dict]
    forced_model: str | None
    forced_effort: str | None
    active_skill_prompt: str
    tier_overrides: dict[tuple[int, int], str]
    # ADR-0070: TurnDeltaRecord the provider stamps onto this turn's user row.
    channel_delta_record: Any = None


@dataclass(frozen=True)
class ModelResult:
    response_text: str
    session_info: Any
    actually_resumed: bool
    renderer: Any
    tier: str | None
    route_judgment: bool


def _delta_chars(record: Any) -> int:
    """Characters of channel-delta lines that go into this turn's prompt."""
    if record is None or not getattr(record, "inject", False):
        return 0
    total = 0
    for name in ("head", "trusted", "untrusted"):
        lines = getattr(record, name, ())
        if isinstance(lines, (tuple, list)):
            total += sum(len(line) for line in lines if isinstance(line, str))
    return total


def _is_reply_or_forward(message: Any) -> tuple[bool, bool]:
    """(reply, forward) for a Discord message; unknown shapes count as both."""
    reference = getattr(message, "reference", None)
    snapshots = getattr(message, "message_snapshots", None)
    try:
        is_reply = reference is not None and bool(getattr(reference, "message_id", None))
        is_forward = bool(snapshots)
    except Exception:
        return True, True
    return is_reply, is_forward


def _route_effort(data: ModelInput, tier: str | None) -> Any:
    """ADR-0079: the router's per-message effort decision (None: not consulted).

    EFFORT_ROUTER_ENABLED (default off) switches it on. Claude only, and a
    /effort override wins: the router is not consulted then. The decision is
    from the message alone; the provider adds the previous-turn check, sends
    a marker only to models that take it and logs the outcome.
    """
    from services.effort_markers import EffortRoute, effort_level, router_enabled
    from services.providers.policy import PROVIDER_CLAUDE

    if data.provider != PROVIDER_CLAUDE or data.forced_effort or not router_enabled():
        return None
    try:
        from config import (
            EFFORT_ROUTER_LOW_EFFORT,
            EFFORT_ROUTER_MAX_CHARS,
            EFFORT_ROUTER_STRICT,
        )
        from services.claude_api.router import effort_route_checks

        low = effort_level(EFFORT_ROUTER_LOW_EFFORT)
        if low is None:
            log.warning("effort_router: EFFORT_ROUTER_LOW_EFFORT is not an effort level")
            return None
        text = (data.raw_user_text or "").strip()
        is_reply, is_forward = _is_reply_or_forward(data.message)
        chars = len(text) + _delta_chars(data.channel_delta_record)
        checks = effort_route_checks(
            text,
            has_attachments=bool(
                data.image_paths or data.text_attachments or data.arbitrary_attachments
            ),
            user_id=getattr(data.message.author, "id", None),
            tier=tier,
            max_chars=EFFORT_ROUTER_MAX_CHARS,
            content_chars=chars,
            is_reply=is_reply,
            is_forward=is_forward,
            strict=EFFORT_ROUTER_STRICT,
        )
    except Exception as exc:
        log.warning("effort_router failed (configured effort): %s", type(exc).__name__)
        return None
    return EffortRoute(low if all(checks.values()) else None, chars, checks)


async def _install_permission_handler(data: ModelInput, config: ModelConfig) -> None:
    from services.claude_api.ask_bridge import judge_approval, set_ask_handler

    async def permission_ask(
        tool_name: str,
        detail: str,
        rule: str,
    ) -> bool:
        from services.work_context import current_conversation
        privacy = current_conversation.get()
        if privacy is not None:
            from services.memory_policy import get_memory_policy
            if not get_memory_policy().is_current(privacy.epoch):
                return False
        approval_message = await data.message.channel.send(
            f"🔐 **ツール承認待ち** `{tool_name}`（rule: `{rule}`）\n"
            f"```\n{detail[:800]}\n```\n"
            "✅/❌ のリアクション、またはこのメッセージへの返信で"
            "指示してください（時間制限なし）",
        )
        await approval_message.add_reaction("✅")
        await approval_message.add_reaction("❌")

        def reaction_check(reaction, user):
            return (
                reaction.message.id == approval_message.id
                and user.id in config.admin_user_ids
                and str(reaction.emoji) in ("✅", "❌")
            )

        def message_check(reply):
            return (
                reply.channel.id == data.message.channel.id
                and reply.author.id in config.admin_user_ids
                and reply.reference is not None
                and reply.reference.message_id == approval_message.id
            )

        while True:
            reaction_task = asyncio.ensure_future(
                data.bot.wait_for("reaction_add", check=reaction_check),
            )
            message_task = asyncio.ensure_future(
                data.bot.wait_for("message", check=message_check),
            )
            try:
                done, _ = await asyncio.wait(
                    {reaction_task, message_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                for pending in (reaction_task, message_task):
                    if not pending.done():
                        pending.cancel()
                await asyncio.gather(
                    reaction_task,
                    message_task,
                    return_exceptions=True,
                )
            result = next(iter(done)).result()
            if isinstance(result, tuple):
                allowed = str(result[0].emoji) == "✅"
            else:
                verdict = await judge_approval(
                    result.content or "",
                    tool_name=tool_name,
                    rule=rule,
                    detail=detail,
                )
                if verdict is None:
                    try:
                        await result.add_reaction("❓")
                    except Exception:
                        pass
                    continue
                allowed = verdict
            try:
                await approval_message.reply(
                    "🆗 許可しました" if allowed else "🚫 拒否しました",
                )
            except Exception:
                pass
            return allowed

    set_ask_handler(permission_ask)


async def invoke_model(
    data: ModelInput,
    *,
    config: ModelConfig,
    deps: ModelDeps,
    calling_phase: Any,
) -> ModelResult:
    """Wire callbacks and invoke the selected provider exactly once."""
    data.job.phase = calling_phase
    await data.status.update(f"📨 {deps.provider_label(data.provider)}へ送信中")
    log.info(
        "Routing provider=%s (restricted=%s, is_thread=%s, model=%s)",
        data.provider,
        not data.caller_is_admin,
        data.is_thread,
        data.forced_model or "<provider-default>",
    )

    renderer_kwargs = {
        "track_task": deps.track_task,
        "job": data.job,
        "split_message": deps.split_message,
        "math_presentation_mode": config.math_presentation_mode,
    }
    if deps.delivery_callback is not None:
        renderer_kwargs["delivery_callback"] = deps.delivery_callback
    renderer = deps.live_renderer(data.message, data.status, **renderer_kwargs)
    if deps.register_renderer is not None:
        deps.register_renderer(renderer)
    incremental_send = renderer.incremental_send
    stream_preview = renderer.stream_preview
    renderer_tool_invocation_send = renderer.tool_invocation_send

    async def tool_invocation_send(*args, **kwargs):
        # LiveRenderer replaces delayed tool notices on consecutive tool
        # events. Drain the previous task before asking it to create the next
        # one so the replacement cannot survive as an orphaned task.
        pending_notice = getattr(renderer, "tool_notice_task", None)
        if pending_notice is not None:
            if not pending_notice.done():
                pending_notice.cancel()
            await asyncio.gather(pending_notice, return_exceptions=True)
        return await renderer_tool_invocation_send(*args, **kwargs)

    scratch_stream = (
        renderer.scratch_stream_preview if config.scratchpad_stream_enabled else None
    )
    scratch_finalize = (
        renderer.scratch_finalize if config.scratchpad_stream_enabled else None
    )
    if config.plan_stream_enabled:

        def plan_stream(text: str):
            return renderer.plan_stream_preview(text, "計画")

        def verify_stream(text: str):
            return renderer.plan_stream_preview(text, "検証")

        plan_finalize = renderer.plan_finalize
    else:
        plan_stream = None
        verify_stream = None
        plan_finalize = None

    sender_speaker_label = deps.speaker_label(data.message.author.id)
    tier = None
    route_judgment = False
    if data.caller_is_admin and config.deliberation_router_enabled:
        try:
            from config import DELIB_ROUTER_AUTO_ENABLED
            from services.claude_api.router import decide_tier

            decision = await decide_tier(
                data.raw_user_text,
                has_attachments=bool(
                    data.image_paths
                    or data.text_attachments
                    or data.arbitrary_attachments
                ),
                auto_enabled=DELIB_ROUTER_AUTO_ENABLED,
            )
            route_judgment = decision.judgment
            tier_override = data.tier_overrides.get(
                (data.message.channel.id, data.message.author.id),
            )
            if tier_override in ("deliberate", "chat"):
                tier = tier_override
                log.info("delib_router overridden by /tier: %s", tier_override)
            else:
                tier = decision.tier
        except Exception as exc:
            log.warning("delib_router failed (chat 扱い): %s", exc)

    deliberate = tier == "deliberate"
    from services.work_context import current_conversation
    privacy_guarded = current_conversation.get() is not None
    buffered = deliberate or privacy_guarded
    if deliberate:
        await data.status.update("🧠 熟考モード")
    if data.caller_is_admin:
        await _install_permission_handler(data, config)

    # The observation log keys idempotency to the Discord message being
    # answered (read by services.observation_scope.scope_mcp_configs).
    from services.observation_scope import current_source_message_id

    message_id = getattr(data.message, "id", None)
    source_token = current_source_message_id.set(
        str(message_id) if message_id is not None else None
    )
    from services.channel_context import current_turn_channel_delta

    delta_token = current_turn_channel_delta.set(data.channel_delta_record)
    from services.effort_markers import current_turn_effort_route

    effort_token = current_turn_effort_route.set(_route_effort(data, tier))
    data.status.spin_start(mode=config.spinner_mode)
    try:
        response_text, session_info, actually_resumed = await deps.call_with_tools(
            data.prompt,
            data.message.channel.id,
            data.sessions,
            provider=data.provider,
            status_callback=data.status.update,
            incremental_text_callback=None if buffered else incremental_send,
            text_stream_callback=None if buffered else stream_preview,
            tool_invocation_callback=None if privacy_guarded else tool_invocation_send,
            scratch_stream_callback=None if privacy_guarded else scratch_stream,
            scratch_finalize_callback=None if privacy_guarded else scratch_finalize,
            thinking_stream_callback=None if privacy_guarded else plan_stream,
            thinking_finalize_callback=None if privacy_guarded else plan_finalize,
            verify_stream_callback=None if privacy_guarded else verify_stream,
            verify_finalize_callback=None if privacy_guarded else plan_finalize,
            progress=data.status.prog,
            tier=tier,
            route_judgment=route_judgment,
            restricted=not data.caller_is_admin,
            raw_user_text=data.raw_user_text,
            is_thread=data.is_thread,
            has_image_attachment=bool(data.image_paths),
            author=sender_speaker_label,
            user_id=data.message.author.id,
            forced_model_override=data.forced_model,
            forced_effort_override=data.forced_effort,
            active_skill_prompt=data.active_skill_prompt,
        )
    finally:
        data.status.spin_stop()
        current_turn_effort_route.reset(effort_token)
        current_turn_channel_delta.reset(delta_token)
        current_source_message_id.reset(source_token)

    return ModelResult(
        response_text=response_text,
        session_info=session_info,
        actually_resumed=actually_resumed,
        renderer=renderer,
        tier=tier,
        route_judgment=route_judgment,
    )
