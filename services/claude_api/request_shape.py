"""Anthropic request-shape helpers shared by the direct API tool loop."""

from config import CLAUDE_MAX_TOKENS, server_side_fallback_supported
from services.claude_api.client import (
    CLAUDE_MAX_TOKENS_OPUS,
    CLI_DEFAULT_SYSTEM_PROMPT,
    CLI_IDENTITY_TEXT,
    CONTEXT_MANAGEMENT_CONFIG,
    OUTPUT_CONFIG,
    THINKING_CONFIG,
    get_attribution_header_value,
    get_metadata,
)
from services.claude_api.model_settings import model_betas, model_thinking
from services.effort_markers import (
    MID_CONVERSATION_OUTPUT_CONFIG_BETA,
    has_effort_markers,
    markers_sendable,
    strip_effort_markers,
)


REFUSAL_FALLBACK_HEADER = "x-is-refusal-fallback"


def _build_cached_system(system_prompt: str, messages: list[dict]) -> list[dict]:
    """Build the four cached system blocks used by the Claude CLI shape."""
    attribution = get_attribution_header_value(messages)
    return [
        {"type": "text", "text": attribution},
        {"type": "text", "text": CLI_IDENTITY_TEXT},
        {
            "type": "text",
            "text": CLI_DEFAULT_SYSTEM_PROMPT,
            "cache_control": {
                "type": "ephemeral",
                "ttl": "1h",
                "scope": "global",
            },
        },
        {
            "type": "text",
            "text": system_prompt,
            "cache_control": {"type": "ephemeral", "ttl": "1h"},
        },
    ]


def _mark_cache_breakpoint(msg: dict) -> dict:
    """Return a copy of ``msg`` with a ttl:1h breakpoint on its last block."""
    msg = dict(msg)
    content = msg["content"]
    if isinstance(content, str):
        msg["content"] = [
            {
                "type": "text",
                "text": content,
                "cache_control": {"type": "ephemeral", "ttl": "1h"},
            },
        ]
    elif isinstance(content, list) and content:
        content = list(content)
        last_block = dict(content[-1])
        last_block["cache_control"] = {"type": "ephemeral", "ttl": "1h"}
        content[-1] = last_block
        msg["content"] = content
    return msg


def _inject_cache_breakpoints(messages: list[dict]) -> list[dict]:
    """Add CLI-compatible breakpoints to the two newest user messages."""
    user_indices = [i for i, message in enumerate(messages) if message["role"] == "user"]
    if not user_indices:
        return messages
    messages = list(messages)
    targets = {user_indices[-1]}
    if len(user_indices) >= 2:
        targets.add(user_indices[-2])
    for target_idx in targets:
        messages[target_idx] = _mark_cache_breakpoint(messages[target_idx])
    return messages


def _build_stream_kwargs_impl(
    *,
    current_model: str,
    cached_system: list[dict],
    messages: list[dict],
    extra_betas,
    output_config_override,
    refusal_fallback_model: str | None,
    tools_for_api,
    extra_headers,
    fallback_used: bool,
    server_side_fallback_enabled: bool,
    refusal_fallback_header: str = REFUSAL_FALLBACK_HEADER,
) -> dict:
    """Assemble the per-turn ``messages.stream`` keyword arguments."""
    max_tokens = (
        CLAUDE_MAX_TOKENS_OPUS
        if "opus" in (current_model or "").lower()
        else CLAUDE_MAX_TOKENS
    )
    betas = model_betas(current_model, extra_betas)
    # ADR-0079: per-message effort markers go out (with their beta) only to a
    # model documented to take them while markers are on; otherwise they are
    # dropped here, so the request is the one without the router.
    if has_effort_markers(messages):
        if markers_sendable(current_model):
            if MID_CONVERSATION_OUTPUT_CONFIG_BETA not in betas:
                betas.append(MID_CONVERSATION_OUTPUT_CONFIG_BETA)
        else:
            messages = strip_effort_markers(messages)
    stream_kwargs = dict(
        model=current_model,
        max_tokens=max_tokens,
        system=cached_system,
        messages=messages,
        betas=betas,
        metadata=get_metadata(),
        thinking=model_thinking(current_model),
        output_config=output_config_override or OUTPUT_CONFIG,
        extra_body={"context_management": CONTEXT_MANAGEMENT_CONFIG},
    )
    # Server-side fallback is declared only for model families verified to
    # accept the body field — an unsupported `fallbacks` is a 400 on EVERY
    # request, not just on a refusal. Unsupported families still get the
    # client-side retry in tool_loop.
    if (
        server_side_fallback_enabled
        and refusal_fallback_model
        and server_side_fallback_supported(current_model)
    ):
        stream_kwargs["extra_body"]["fallbacks"] = [
            {"model": refusal_fallback_model}
        ]
    if tools_for_api:
        stream_kwargs["tools"] = sorted(tools_for_api, key=lambda tool: tool.get("name", ""))
    merged_headers = dict(extra_headers or {})
    if fallback_used:
        merged_headers[refusal_fallback_header] = "true"
    if merged_headers:
        stream_kwargs["extra_headers"] = merged_headers
    return stream_kwargs
