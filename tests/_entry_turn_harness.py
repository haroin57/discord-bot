"""Drive one real Claude-provider turn through ``entry.call_with_tools``.

Not a test module (the leading underscore keeps pytest from collecting it).
The provider runs unchanged — replay load, compaction checks, the real
``run_agent_loop`` and the JSONL persist step — against a scripted API
client, so tests can compare what was sent with what is replayed next turn.
No network: the client, MCP selection and memory hooks are fakes.
"""

from __future__ import annotations

import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock


class FakeStream:
    """Async context manager standing in for ``beta.messages.stream``."""

    def __init__(self, final=None, exc: BaseException | None = None):
        self._final = final
        self._exc = exc

    async def __aenter__(self):
        if self._exc is not None:
            raise self._exc
        return self

    async def __aexit__(self, *_):
        return False

    def __aiter__(self):
        return self._events()

    async def _events(self):
        return
        yield  # pragma: no cover

    async def get_final_message(self):
        return self._final


def block(type_: str, **kw):
    return SimpleNamespace(type=type_, **kw)


def _usage():
    return SimpleNamespace(
        input_tokens=10, output_tokens=5,
        cache_read_input_tokens=0, cache_creation_input_tokens=0,
    )


def end_turn(text: str, *, thinking: str | None = None) -> FakeStream:
    content = []
    if thinking is not None:
        content.append(block("thinking", thinking=thinking, signature="sig-" + thinking))
    content.append(block("text", text=text))
    return FakeStream(SimpleNamespace(
        content=content, stop_reason="end_turn", usage=_usage(), id="msg_end",
    ))


def tool_turn(tool_id: str, name: str = "Read", *, thinking: str | None = None):
    content = []
    if thinking is not None:
        content.append(block("thinking", thinking=thinking, signature="sig-" + thinking))
    content.append(block("tool_use", id=tool_id, name=name, input={"file_path": "a"}))
    return FakeStream(SimpleNamespace(
        content=content, stop_reason="tool_use", usage=_usage(), id="msg_tool",
    ))


def fake_client(*streams):
    """A client whose ``beta.messages.stream`` replays ``streams`` in order.

    Returns ``(client, calls)``; ``calls`` collects a deep copy of every
    request's keyword arguments.
    """
    calls: list[dict] = []
    queue = list(streams)
    client = MagicMock()

    def stream(**kwargs):
        calls.append(copy.deepcopy(kwargs))
        return queue.pop(0)

    client.beta.messages.stream = stream
    return client, calls


def install(monkeypatch) -> None:
    """Patch the provider's outside world for an in-process admin turn."""
    from services.claude_api import entry

    monkeypatch.setattr(entry, "select_mcp_servers", AsyncMock(return_value={}))


async def run_turn(
    monkeypatch,
    prompt: str,
    channel_id: int,
    *streams,
    raw_user_text: str | None = None,
    **kwargs,
):
    """Run one turn; returns ``(reply_text, calls)``."""
    from services.claude_api import entry

    client, calls = fake_client(*streams)
    monkeypatch.setattr(entry, "_make_api_client", AsyncMock(return_value=client))
    kwargs.setdefault("author", "alice")
    kwargs.setdefault("user_id", 111)
    text, _info, _resumed = await entry.call_with_tools(
        prompt, channel_id, {},
        raw_user_text=prompt if raw_user_text is None else raw_user_text,
        **kwargs,
    )
    return text, calls
