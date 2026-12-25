"""MCP subprocess pool + tool dispatch for the direct-API path.

Wraps the Python ``mcp`` SDK so the tool_loop can advertise MCP-provided
tools to the Anthropic API and dispatch calls back to the right server.
The CLI used to own this lifecycle; in the direct-API world we own it.

Lifecycle is managed via ``AsyncExitStack``: ``spawn_servers()`` returns
a context-manager-shaped wrapper; the tool_loop's entry function should
own that stack so a crash anywhere in the loop guarantees ``aclose()``
is called and child PIDs SIGTERMed.

Local stdio transports expose their exact ``asyncio.subprocess.Process`` to an
observer. Cleanup is restricted to those registered handles; this module never
discovers processes from command lines, argv, or environment data.
"""

import asyncio
import hashlib
import json
import logging
import os
import time
from collections.abc import Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import anyio
from mcp import ClientSession
from mcp.shared.exceptions import McpError
from mcp.types import CONNECTION_CLOSED

from services.claude_api.mcp_transport import ProcessObserver, managed_stdio_client
from services.claude_api.subprocess_runner import (
    await_before_deadline,
    await_cleanup_task,
    build_allowlisted_env,
    deadline_after,
)

# SSE transport is still supported for remote MCP servers that expose it.
try:
    from mcp.client.sse import sse_client  # type: ignore

    _HAS_SSE_TRANSPORT = True
except ImportError:  # pragma: no cover
    sse_client = None  # type: ignore
    _HAS_SSE_TRANSPORT = False

# streamable_http is optional / version-dependent — guard the import.
try:
    from mcp.client.streamable_http import streamablehttp_client  # type: ignore

    _HAS_HTTP_TRANSPORT = True
except ImportError:  # pragma: no cover
    streamablehttp_client = None  # type: ignore
    _HAS_HTTP_TRANSPORT = False

log = logging.getLogger(__name__)


def owner_tasks_enabled() -> bool:
    """``MCP_OWNER_TASKS`` (default "1"): spawn and close every MCP server in
    its own owner task. "0" restores the inline spawn in the calling task and
    also forces off the eager-spawn gather, parallel MCP tool calls and the
    persistent pool, none of which is safe without owner tasks."""
    return os.environ.get("MCP_OWNER_TASKS", "1") == "1"


def lazy_static_spawn_enabled() -> bool:
    """``MCP_LAZY_STATIC_SPAWN`` (default "1"): a selected server that has a
    static schema is not spawned before the request; its tools are advertised
    from the static schema and the first call spawns it. "0" restores the
    eager spawn (and live tool list) of every selected non-always server."""
    return os.environ.get("MCP_LAZY_STATIC_SPAWN", "1") == "1"


def _log_spawned(reason: str, name: str, handle: "McpServerHandle", started: float) -> None:
    log.info(
        "MCP spawned (%s): %s (%d tools) in %.2fs",
        reason,
        name,
        len(handle.tools),
        time.monotonic() - started,
    )


@dataclass
class McpServerHandle:
    """Live MCP server connection + its tool list."""

    key: str
    session: ClientSession
    tools: list[Any] = field(default_factory=list)  # mcp.Tool
    # False when list_tools returned a nextCursor (only the first page is
    # read), so ``tools`` cannot prove that a tool is missing.
    tools_complete: bool = True


async def _enter_task_affine_session(
    stack: AsyncExitStack,
    session: ClientSession,
) -> ClientSession:
    """Enter a ClientSession and retry its task-affine exit after cancellation.

    MCP's BaseSession enters an AnyIO TaskGroup in ``__aenter__``.  AnyIO
    requires its cancel scope to be exited from that same asyncio task, so the
    session cannot be closed in a shield helper task.  AsyncExitStack normally
    pops an exit callback before awaiting it; if that one await is cancelled,
    calling ``stack.aclose()`` again cannot retry the half-finished session
    exit.  Register a retrying callback around this task-affine context only.
    The first delivered cancellation is re-raised after the session has
    finished closing, allowing the surrounding stack to clean later contexts.
    """
    entered = await session.__aenter__()

    async def close_session(exc_type, exc, traceback) -> bool | None:
        first_cancel: asyncio.CancelledError | None = None
        while True:
            try:
                suppressed = await session.__aexit__(exc_type, exc, traceback)
            except asyncio.CancelledError as cancel_exc:
                if first_cancel is None:
                    first_cancel = cancel_exc
                continue
            if first_cancel is not None:
                raise first_cancel
            return suppressed

    stack.push_async_exit(close_session)
    return entered


async def _spawn_one(
    stack: AsyncExitStack,
    name: str,
    cfg: dict,
    *,
    process_observer: ProcessObserver | None = None,
) -> McpServerHandle:
    """Open transport, initialize session, list tools. Registers exits in stack."""
    startup_timeout = max(0.1, float(cfg.get("startup_timeout", 30.0)))
    deadline = deadline_after(startup_timeout)
    local_stack = AsyncExitStack()
    await local_stack.__aenter__()
    try:
        transport = cfg.get("type")
        if transport == "sse":
            if not _HAS_SSE_TRANSPORT:
                raise RuntimeError(
                    f"MCP SSE transport not available, cannot spawn '{name}'",
                )
            read, write = await await_before_deadline(
                local_stack.enter_async_context(
                    sse_client(  # type: ignore[misc]
                        cfg["url"],
                        headers=cfg.get("headers") or {},
                        timeout=cfg.get("timeout", 5),
                        sse_read_timeout=cfg.get("sse_read_timeout", 300),
                    )
                ),
                deadline,
            )
        elif transport == "http":
            if not _HAS_HTTP_TRANSPORT:
                raise RuntimeError(
                    f"MCP HTTP transport not available, cannot spawn '{name}'",
                )
            ctx = streamablehttp_client(  # type: ignore[misc]
                cfg["url"],
                headers=cfg.get("headers") or {},
            )
            transport_result = await await_before_deadline(
                local_stack.enter_async_context(ctx),
                deadline,
            )
            read, write = transport_result[0], transport_result[1]
        else:
            argv = [cfg["command"], *(cfg.get("args") or [])]
            observer_kwargs = (
                {"process_observer": process_observer}
                if process_observer is not None
                else {}
            )
            read, write = await await_before_deadline(
                local_stack.enter_async_context(
                    managed_stdio_client(
                        argv,
                        env=build_allowlisted_env(cfg.get("env") or {}),
                        cwd=cfg.get("cwd"),
                        deadline=deadline,
                        **observer_kwargs,
                    )
                ),
                deadline,
            )

        session = await await_before_deadline(
            _enter_task_affine_session(local_stack, ClientSession(read, write)),
            deadline,
        )
        await await_before_deadline(session.initialize(), deadline)
        tools_resp = await await_before_deadline(session.list_tools(), deadline)
    except BaseException as exc:
        # ClientSession owns an AnyIO TaskGroup whose cancel scope must be
        # exited by the same asyncio task that entered it.  Moving aclose() to
        # await_cleanup_task()'s helper task makes ClientSession.__aexit__ call
        # cancel_scope.cancel() from the wrong task.  On an ordinary startup
        # failure (for example, a stdio child exiting before initialize) that
        # cancels this request task and turns a recoverable MCP error into an
        # unhandled CancelledError at bot.on_message.
        #
        # AsyncExitStack continues unwinding its remaining callbacks when an
        # additional cancellation arrives.  Keep the task-affine stack in the
        # current task and, for a request that was already cancelled, preserve
        # the first cancellation reason after cleanup finishes.
        try:
            await local_stack.aclose()
        except BaseException as cleanup_exc:
            if isinstance(exc, asyncio.CancelledError):
                raise exc from cleanup_exc
            raise
        raise
    await stack.enter_async_context(local_stack.pop_all())
    return McpServerHandle(
        key=name,
        session=session,
        tools=tools_resp.tools,
        tools_complete=not getattr(tools_resp, "nextCursor", None),
    )


async def spawn_servers(
    cfg: dict[str, dict],
    stack: AsyncExitStack,
    *,
    process_observer: ProcessObserver | None = None,
) -> dict[str, McpServerHandle]:
    """Spawn every server in ``cfg``; caller owns ``stack`` for cleanup."""
    handles: dict[str, McpServerHandle] = {}
    for name, server_cfg in cfg.items():
        try:
            if process_observer is None:
                handles[name] = await _spawn_one(stack, name, server_cfg)
            else:
                handles[name] = await _spawn_one(
                    stack,
                    name,
                    server_cfg,
                    process_observer=process_observer,
                )
            log.info("MCP spawned: %s (%d tools)", name, len(handles[name].tools))
        except Exception as exc:
            log.error("MCP spawn failed for %s: %s", name, exc)
            # Continue with the other servers; the user may still get useful
            # behavior with a subset (mirrors claude_sdk behavior, where the
            # CLI also tolerated single-server failures).
    return handles


def mcp_tools_to_anthropic(handles: dict[str, McpServerHandle]) -> list[dict]:
    """Convert MCP Tool definitions into the Anthropic tools-API schema."""
    out: list[dict] = []
    for h in handles.values():
        for tool in h.tools:
            qualified_name = f"mcp__{h.key}__{tool.name}"
            out.append(
                {
                    "name": qualified_name,
                    "description": getattr(tool, "description", "") or "",
                    "input_schema": (
                        getattr(tool, "inputSchema", None)
                        or {"type": "object", "properties": {}}
                    ),
                }
            )
    return out


# Static MCP tool schemas that we advertise on every admin API request even
# when the upstream MCP process isn't spawned yet. The actual process is
# spawned lazily by McpPool.call_tool() when Claude emits a tool_use for
# one of these names. Mem0 sits here so Kanae can record durable facts
# without selector heuristics having to detect "I should remember this"
# first; the WEB-tier servers (x-scraper / brave-search) were added
# 2026-05-16 after a turn-30 exhaustion incident where
# pick_mcp_servers() dropped WEB tier on a short follow-up message, the
# tools fell out of advertised_tools, and Kanae burned the whole loop
# searching for tools that no longer existed in her schema list.
STATIC_MCP_TOOL_SCHEMAS: dict[str, list[dict]] = {
    "mem0": [
        {
            "name": "mcp__mem0__search",
            "description": (
                "Search shared Mem0 long-term memory. Results carry metadata "
                "(category, importance 1-5, tier Live/Hot/Warm/Cold, "
                "mention_count) — prefer high-importance fresh facts. "
                "smart=true enables Haiku query-rewrite + rerank (slower, "
                "use only for explicit recall asks). "
                "【いつ呼ぶか】自動注入された記憶に無い過去の事実・好み・"
                "出来事を確認したいとき、「覚えてる？」系の明示的な想起依頼の"
                "ときに呼ぶ。"
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "limit": {"type": "integer", "default": 5},
                    "user_id": {"type": "string"},
                    "smart": {"type": "boolean", "default": False},
                },
                "required": ["query"],
            },
        },
        {
            "name": "mcp__mem0__add",
            "description": (
                "Store a conversation turn so Mem0 can extract durable "
                "long-term facts (auto-classified into category / importance "
                "/ tier). "
                "【いつ呼ぶか】ユーザーが「覚えて」と言ったとき、または今後の"
                "会話で参照すべき新事実（好み・予定・決定事項）が出たときに"
                "呼ぶ。雑談の逐語保存には使わない（自動バッチ保存が別にある）。"
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "user_message": {"type": "string"},
                    "assistant_message": {"type": "string"},
                    "user_id": {"type": "string"},
                    "context": {"type": "string"},
                },
                "required": ["user_message", "assistant_message"],
            },
        },
        # Observation log (services/observations.py): numbers stay a time
        # series outside Mem0. user_id/source_msg_id are bound by the bot
        # (services/observation_scope.py), so the model should omit them.
        {
            "name": "mcp__mem0__log_observation",
            "description": (
                "Record one number the user reported about themselves: "
                "weight(kg) / body_fat(%) / kcal / protein・fat・carbs(g) / "
                "steps(歩). One call per number; corrections pass supersedes="
                "<obs id> (never re-log) and keep the fields you omit "
                "(meal_slot=\"\" / item=\"\" clear them). basis: user_stated "
                "(default) / label "
                "(nutrition label) / estimate (you estimated: also give inputs = "
                "what and how much as the user said, method = method/version, "
                "value_low/value_high). Meal metrics take meal_slot "
                "breakfast/lunch/dinner/snack and item per food; no slot and no "
                "item = the user's whole-day total. Omit user_id. "
                "【いつ呼ぶか】ユーザーが自分の体重・食事のカロリー/栄養素・"
                "歩数などの数値を言ったとき。これらは add (Mem0) に入れない。"
            ),
            # The bot validates tool input against this schema and journals a
            # failure WITH the offending value (tool_execution: "input
            # validation failed: ..."). Fields that can carry a health value
            # therefore accept any JSON: the server parses them and rejects
            # bad ones with a content-free message instead.
            "input_schema": {
                "type": "object",
                "properties": {
                    "metric": {"type": "string"},
                    "value": {"description": "number in the metric's unit (kg, %, kcal, g, 歩)"},
                    "unit": {"type": "string"},
                    "basis": {"type": "string",
                              "enum": ["user_stated", "label", "estimate"]},
                    "observed_date": {"type": "string",
                                      "description": "YYYY-MM-DD (JST) or today/yesterday, counted "
                                                     "from the day the user's message was sent "
                                                     "(the default)"},
                    "meal_slot": {"type": "string",
                                  "description": "breakfast / lunch / dinner / snack"},
                    "item": {"description": "food name (text)"},
                    "value_low": {"description": "number: lower bound of an estimate"},
                    "value_high": {"description": "number: upper bound of an estimate"},
                    "inputs": {"description": "what and how much was eaten, as the user "
                                              "said it (text or JSON)"},
                    "method": {"type": "string"},
                    "supersedes": {"type": "string"},
                    "retract": {"type": "boolean", "default": False},
                    "user_id": {"type": "string"},
                    "source_msg_id": {"type": "string"},
                },
                "required": ["metric"],
            },
        },
        {
            "name": "mcp__mem0__query_observations",
            "description": (
                "List the speaker's logged numbers (latest value of each, "
                "corrections applied) for a metric and JST date range. "
                "【いつ呼ぶか】体重・摂取カロリー・歩数の推移や過去の値を聞かれたとき"
                "（Mem0 search ではなくこちら）。"
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "metric": {"type": "string"},
                    "date_from": {"type": "string"},
                    "date_to": {"type": "string"},
                    "user_id": {"type": "string"},
                    "limit": {"type": "integer", "default": 100},
                },
            },
        },
        {
            "name": "mcp__mem0__daily_summary",
            "description": (
                "One JST day's totals for the speaker: meal kcal/nutrients "
                "summed per meal, latest weight/steps. "
                "【いつ呼ぶか】「今日何kcal食べた？」など1日の集計を聞かれたとき。"
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "date": {"type": "string"},
                    "user_id": {"type": "string"},
                },
            },
        },
    ],
}


_STATIC_SCHEMA_JSON = Path(__file__).with_name("static_mcp_schemas.json")


def _load_static_schemas_from_disk() -> None:
    """Merge the on-disk WEB-tier schema dump into STATIC_MCP_TOOL_SCHEMAS.

    The dump is produced by scripts/dump_mcp_tool_schemas.py against the
    live MCP servers, so the in-Python source of truth doesn't have to
    hand-mirror multi-hundred-line enum schemas (brave-search alone is
    ~800 lines). Missing or malformed dump is non-fatal: those servers
    just won't be statically advertised, matching pre-2026-05-16
    behavior.
    """
    if not _STATIC_SCHEMA_JSON.is_file():
        return
    try:
        with _STATIC_SCHEMA_JSON.open(encoding="utf-8") as f:
            payload = json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        log.warning(
            "static_mcp_schemas.json load failed (%s); WEB MCP tools "
            "will fall back to keyword-gated advertisement",
            exc,
        )
        return
    if not isinstance(payload, dict):
        log.warning("static_mcp_schemas.json: expected dict at top level")
        return
    for server_key, tools in payload.items():
        # 空リストは「dump 失敗の残骸」でしかないので無視する。extend([]) でも
        # 実害はないが、将来 setdefault 側の意味論が変わっても正常スキーマを
        # 空で確定させないよう明示的に弾いておく。
        if not isinstance(tools, list) or not tools:
            continue
        bucket = STATIC_MCP_TOOL_SCHEMAS.setdefault(server_key, [])
        # name dedupe: Python 内ハードコード（例: mem0 の enriched description）
        # が優先。dump にも同名 tool が入っていても二重広告しない。
        existing = {t.get("name") for t in bucket}
        bucket.extend(t for t in tools if t.get("name") not in existing)


_load_static_schemas_from_disk()


def static_mcp_tools_to_anthropic(keys) -> list[dict]:
    """Return Anthropic tool schemas for the given static MCP keys.

    Unlike ``mcp_tools_to_anthropic``, this does not require the MCP
    server to be spawned — the schemas are baked in. Spawn happens at
    tool_use time via ``McpPool.call_tool()``.
    """
    from services.mcp_control import filter_enabled_mcp_keys

    out: list[dict] = []
    for key in filter_enabled_mcp_keys(keys):
        out.extend(dict(tool) for tool in STATIC_MCP_TOOL_SCHEMAS.get(key, []))
    return out


def _parse_qualified_tool_name(qualified_name: str) -> tuple[str, str]:
    """Split ``mcp__server__tool`` into ``(server, tool_name)``."""
    try:
        _, server, tool_name = qualified_name.split("__", 2)
    except ValueError as exc:
        raise ValueError(
            f"malformed MCP tool name {qualified_name!r}, want mcp__server__tool",
        ) from exc
    return server, tool_name


async def _dispatch_tool_call(
    handle: McpServerHandle, tool_name: str, args: dict
) -> str:
    """Call a tool on a live handle and stringify the response content blocks.

    Anthropic's ``tool_result.content`` is a string, so TextContent /
    ImageContent / EmbeddedResource blocks are flattened to text here.
    """
    result = await handle.session.call_tool(tool_name, args)

    parts: list[str] = []
    for block in getattr(result, "content", []) or []:
        block_type = getattr(block, "type", None)
        if block_type == "text":
            parts.append(getattr(block, "text", "") or "")
        elif block_type == "image":
            mime = getattr(block, "mimeType", "?")
            data = getattr(block, "data", "") or ""
            parts.append(f"[image: {mime}, {len(data)} bytes base64]")
        else:
            # Unknown / embedded resource — fall back to repr.
            parts.append(str(block))
    return "\n".join(parts) or "(empty)"


async def call_mcp_tool(
    handles: dict[str, McpServerHandle],
    qualified_name: str,
    args: dict,
) -> str:
    """Dispatch a ``mcp__server__tool`` call to the right session.

    Deprecated for direct use inside the agent loop — prefer
    :class:`McpPool` which adds auto-spawn fallback. Kept for backwards
    compatibility with tests and any caller that already manages handles.
    """
    server, tool_name = _parse_qualified_tool_name(qualified_name)
    handle = handles.get(server)
    if handle is None:
        raise KeyError(f"MCP server '{server}' is not spawned")
    return await _dispatch_tool_call(handle, tool_name, args)


def _mark_retrieved(fut: asyncio.Future) -> None:
    # A startup failure is reported to every waiter; when all of them were
    # cancelled, nobody reads it. Read it here so asyncio does not log it.
    if not fut.cancelled():
        fut.exception()


class _ServerOwner:
    """One task that enters, holds and exits one MCP server's exit stack.

    ``ClientSession`` and the stdio transport hold AnyIO task groups whose
    cancel scopes must be exited by the task that entered them. The owner task
    runs ``_spawn_one`` in its own ``AsyncExitStack``, publishes the handle (or
    the startup exception) through ``ready``, waits for a stop request and then
    unwinds that stack in the same task. Which task asked for the server (an
    eager-spawn gather child, a parallel tool call) and which task closes the
    pool no longer matter.
    """

    def __init__(
        self,
        name: str,
        cfg: dict,
        *,
        reason: str,
        process_observer: ProcessObserver | None,
        capture_process: bool = False,
    ) -> None:
        self.key = name
        self._cfg = cfg
        self._reason = reason
        self._process_observer = process_observer
        self._capture_process = capture_process
        # The stdio child, when captured; a kept server whose child exited is
        # never lent again.
        self.process: asyncio.subprocess.Process | None = None
        self.ready: asyncio.Future[McpServerHandle] = (
            asyncio.get_running_loop().create_future()
        )
        self.ready.add_done_callback(_mark_retrieved)
        self._stop = asyncio.Event()
        self.task = asyncio.create_task(self._run(), name=f"mcp-owner:{name}")

    @property
    def failed(self) -> bool:
        """The server never started, or its owner already ended (a transport
        crash or child exit after ``ready``): its handle must not be used.
        A captured stdio child that exited counts too: the task stays alive
        until stopped, but the session can no longer answer."""
        if self.process is not None and self.process.returncode is not None:
            return True
        return self.task.done() or (
            self.ready.done()
            and (self.ready.cancelled() or self.ready.exception() is not None)
        )

    def _observer(self) -> ProcessObserver | None:
        if not self._capture_process:
            return self._process_observer
        outer = self._process_observer

        def observe(process: asyncio.subprocess.Process):
            self.process = process
            return outer(process) if outer is not None else None

        return observe

    async def _run(self) -> None:
        started = time.monotonic()
        observer = self._observer()
        async with AsyncExitStack() as stack:
            try:
                if observer is None:
                    handle = await _spawn_one(stack, self.key, self._cfg)
                else:
                    handle = await _spawn_one(
                        stack,
                        self.key,
                        self._cfg,
                        process_observer=observer,
                    )
            except asyncio.CancelledError:
                self.ready.cancel()
                raise
            except Exception as exc:
                log.warning(
                    "MCP spawn (%s) failed for %s: %s: %s",
                    self._reason, self.key, type(exc).__name__, exc,
                )
                if not self.ready.done():
                    self.ready.set_exception(exc)
                return
            except BaseException as exc:
                if not self.ready.done():
                    self.ready.set_exception(exc)
                raise
            if self.ready.done():
                # Stop was requested while starting; unwind right away.
                return
            _log_spawned(self._reason, self.key, handle, started)
            self.ready.set_result(handle)
            await self._stop.wait()

    def request_stop(self) -> None:
        """Ask the owner to unwind; a spawn still in progress is cancelled."""
        if not self.ready.done():
            # _spawn_one unwinds its partial stack inside the owner task.
            self.task.cancel()
            self.ready.cancel()
        self._stop.set()


async def _wait_owners(owners: list[_ServerOwner]) -> None:
    results = await asyncio.gather(
        *(owner.task for owner in owners), return_exceptions=True
    )
    for owner, result in zip(owners, results):
        if isinstance(result, Exception):
            log.warning("MCP close failed for %s: %s", owner.key, result)


# --- Kept servers (issue #151 B4) ------------------------------------------
# A server that a turn called may stay alive after the turn and be lent to the
# next turn, which then skips the spawn. Only McpPool(persist=True) (the turn
# entry point) takes part. A kept server still lives in its owner task, and
# every close goes through request_stop(), so it unwinds in that task.

_DEFAULT_PERSIST_KEYS = (
    "x-scraper,yfj-quote,nikkei-indexes,polymarket,minkabu-fx,brave-search"
)
# Never kept, whatever MCP_POOL_PERSIST_KEYS says: mem0 carries a per-request
# observation scope, playwright holds a browser, github and inshi-vault write,
# the rest are gated per user.
_NEVER_PERSIST_KEYS = frozenset({
    "mem0", "playwright", "realestate", "nature-remo", "kanae-alarm",
    "agentic-inbox", "github", "inshi-vault", "minecraft",
})
_KEPT_PING_TIMEOUT_S = 2.0
_MEMORY_HIGH_FRACTION = 0.75


def persist_enabled() -> bool:
    """``MCP_POOL_PERSIST`` (default "1"): keep eligible servers that a turn
    called alive for later turns. "0" restores the per-turn lifecycle. Forced
    off with ``MCP_OWNER_TASKS=0``."""
    return os.environ.get("MCP_POOL_PERSIST", "1") == "1" and owner_tasks_enabled()


def _persist_keys() -> set[str]:
    # MCP_POOL_PERSIST_KEYS: comma-separated servers that may be kept, stdio
    # and HTTP alike; "" keeps none. _NEVER_PERSIST_KEYS always wins.
    raw = os.environ.get("MCP_POOL_PERSIST_KEYS", _DEFAULT_PERSIST_KEYS)
    return {key.strip() for key in raw.split(",") if key.strip()}


def _env_number(name: str, default: float) -> float:
    try:
        return max(0.0, float(os.environ.get(name, default)))
    except ValueError:
        return default


def _idle_ttl_s() -> float:
    # MCP_POOL_IDLE_TTL_S (default 300): a kept server unused this long closes.
    return _env_number("MCP_POOL_IDLE_TTL_S", 300.0)


def _max_kept_stdio() -> int:
    # MCP_POOL_MAX_STDIO (default 2): kept stdio servers; the least recently
    # used one closes first. HTTP connections are not counted.
    return int(_env_number("MCP_POOL_MAX_STDIO", 2))


def _is_http(cfg: dict) -> bool:
    return cfg.get("type") in ("http", "sse")


def _persist_eligible(name: str, cfg: dict) -> bool:
    if name in _NEVER_PERSIST_KEYS:
        return False
    if any(str(key).upper().startswith("OBS") for key in cfg.get("env") or {}):
        return False  # stamped per request (observation scope)
    if any("obs-" in str(key).lower() for key in cfg.get("headers") or {}):
        return False
    return name in _persist_keys()


def _read_only_call(qualified_name: str) -> bool:
    # Local import: tool_concurrency imports this module.
    from services.claude_api.tool_concurrency import CONCURRENCY_SAFE_MCP_TOOLS

    return qualified_name in CONCURRENCY_SAFE_MCP_TOOLS


def _config_fingerprint(cfg: dict) -> str:
    # Command, args, env, cwd, URL and headers: any change means a fresh spawn.
    blob = json.dumps(cfg, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _memory_use(
    proc_cgroup: str = "/proc/self/cgroup", root: str = "/sys/fs/cgroup"
) -> tuple[float, str] | None:
    """The cgroup v2 share of ``memory.high`` in use, and what was measured.

    Anonymous memory (``anon`` in ``memory.stat``) is measured, because
    ``memory.current`` also counts page cache the kernel can reclaim. Without
    a readable ``anon`` it falls back to ``memory.current``. None when unknown:
    no cgroup v2 (macOS, cgroup v1) or no ``memory.high`` limit. Callers then
    keep servers, bounded by MCP_POOL_MAX_STDIO.
    """
    try:
        with open(proc_cgroup, encoding="utf-8") as fh:
            group = next(
                (line[3:].strip() for line in fh if line.startswith("0::")), None
            )
        if group is None:
            return None
        base = Path(root) / group.lstrip("/")
        high = (base / "memory.high").read_text(encoding="utf-8").strip()
        if high == "max":
            return None
        limit = int(high)
        used, kind = None, "anon"
        try:
            for line in (base / "memory.stat").read_text(encoding="utf-8").splitlines():
                name, _, value = line.partition(" ")
                if name == "anon":
                    used = int(value)
                    break
        except (OSError, ValueError):
            used = None
        if used is None:
            used = int((base / "memory.current").read_text(encoding="utf-8").strip())
            kind = "current"
    except (OSError, ValueError):
        return None
    if limit <= 0:
        return None
    return used / limit, kind


class _LogLimiter:
    """At most one line per ``interval_s``; counts the lines it held back."""

    def __init__(self, interval_s: float) -> None:
        self.interval_s = interval_s
        self.last: float | None = None
        self.held_back = 0

    def admit(self) -> int | None:
        """None to skip this line, else how many were skipped before it."""
        now = time.monotonic()
        if self.last is not None and now - self.last < self.interval_s:
            self.held_back += 1
            return None
        held_back, self.held_back, self.last = self.held_back, 0, now
        return held_back


# Every borrow and give-back re-checks memory, so under pressure the line
# would repeat on every turn.
_memory_log = _LogLimiter(60.0)


def _memory_blocks_keeping(action: str) -> bool:
    """True above 75% of ``memory.high``; logs the share and ``action``
    (at most once a minute)."""
    use = _memory_use()
    if use is None or use[0] <= _MEMORY_HIGH_FRACTION:
        return False
    held_back = _memory_log.admit()
    if held_back is not None:
        log.info(
            "MCP pool: memory %s at %.0f%% of memory.high (limit %d%%); %s"
            " (%d similar lines skipped since the last one)",
            use[1],
            use[0] * 100,
            int(_MEMORY_HIGH_FRACTION * 100),
            action,
            held_back,
        )
    return True


_kept_task_registrar: Callable[[asyncio.Task], object] | None = None


def set_kept_task_registrar(
    registrar: Callable[[asyncio.Task], object] | None,
) -> None:
    """Hand the owner task of every kept server to the process's task tracking.

    The bot passes ``RuntimeResources.register_task``, so shutdown accounts
    for the owner tasks; it also closes kept servers before it cancels tasks.
    Without a registrar nothing is kept, and a registrar that raises (shutdown
    has started) means the server is not kept.
    """
    global _kept_task_registrar
    _kept_task_registrar = registrar


@dataclass(eq=False)
class _KeptServer:
    key: str
    fingerprint: str
    owner: _ServerOwner
    handle: McpServerHandle
    stdio: bool
    last_used: float
    lent: bool = False
    retired: bool = False  # closes when given back
    timer: asyncio.TimerHandle | None = None

    def alive(self) -> bool:
        if self.owner.task.done():
            return False
        process = self.owner.process
        return process is None or process.returncode is None

    def cancel_timer(self) -> None:
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None


class _KeptServers:
    """Kept servers: at most one per key, lent to one turn at a time."""

    def __init__(self) -> None:
        self._entries: dict[str, _KeptServer] = {}
        self._stopping: set[asyncio.Task] = set()
        self._loop: asyncio.AbstractEventLoop | None = None

    def _bind_loop(self) -> bool:
        loop = asyncio.get_running_loop()
        if self._loop is loop:
            return True
        # Owner tasks of another (finished) event loop can be neither lent
        # nor awaited from this one.
        self._entries.clear()
        self._stopping.clear()
        self._loop = loop
        return False

    def borrow(self, key: str, fingerprint: str) -> _KeptServer | None:
        self._bind_loop()
        entry = self._entries.get(key)
        if entry is None or entry.lent:
            return None
        if entry.fingerprint != fingerprint:
            self._drop(entry, "config changed")
            return None
        if not entry.alive():
            self._drop(entry, "server exited")
            return None
        entry.cancel_timer()
        entry.lent = True
        self._relieve_memory()
        return entry

    def give_back(
        self, entry: _KeptServer, *, used: bool, keep: bool, reason: str
    ) -> None:
        entry.lent = False
        if used:
            entry.last_used = time.monotonic()
        if keep and not entry.retired and entry.alive() and (
            self._entries.get(entry.key) is entry
        ):
            self._schedule_expiry(entry)
            self._relieve_memory()
            return
        self._stop(entry, reason if not entry.retired else "retired")

    def _relieve_memory(self) -> None:
        # Under memory pressure, idle kept stdio servers close now instead of
        # at their TTL. Lent ones are in use; HTTP ones hold no process.
        idle = [e for e in self._entries.values() if e.stdio and not e.lent]
        if idle and _memory_blocks_keeping("closing idle kept stdio servers"):
            for entry in idle:
                self._stop(entry, "memory")

    def adopt(
        self,
        key: str,
        fingerprint: str,
        owner: _ServerOwner,
        handle: McpServerHandle,
        *,
        stdio: bool,
    ) -> bool:
        """Take over a turn's owner; False leaves it to the caller to stop."""
        self._bind_loop()
        current = self._entries.get(key)
        if current is not None:
            if current.fingerprint == fingerprint and current.alive():
                return False  # one kept server per key
            self._drop(current, "replaced")
        entry = _KeptServer(
            key, fingerprint, owner, handle, stdio, last_used=time.monotonic()
        )
        registrar = _kept_task_registrar
        if registrar is None or not entry.alive():
            return False  # no process task tracking: never outlive the turn
        try:
            registrar(owner.task)
        except Exception as exc:
            log.info("MCP pool: not keeping %s (%s)", key, exc)
            return False
        self._entries[key] = entry

        def forget(task: asyncio.Task) -> None:
            self._forget(entry, task)

        owner.task.add_done_callback(forget)
        log.info("MCP pool: keeping %s for later turns", key)
        self._evict_over_limit()
        if self._entries.get(key) is entry:
            self._schedule_expiry(entry)
        return True

    def _evict_over_limit(self) -> None:
        stdio = sorted(
            (e for e in self._entries.values() if e.stdio),
            key=lambda e: (e.lent, e.last_used),
        )
        for entry in stdio[: max(0, len(stdio) - _max_kept_stdio())]:
            self._drop(entry, "MCP_POOL_MAX_STDIO")

    def _schedule_expiry(self, entry: _KeptServer) -> None:
        entry.cancel_timer()
        delay = max(0.0, entry.last_used + _idle_ttl_s() - time.monotonic())
        entry.timer = asyncio.get_running_loop().call_later(
            delay, self._expire, entry
        )

    def _expire(self, entry: _KeptServer) -> None:
        entry.timer = None
        if self._entries.get(entry.key) is entry and not entry.lent:
            self._stop(entry, "idle")

    def _drop(self, entry: _KeptServer, reason: str) -> None:
        """Remove from the registry; a lent server closes when given back."""
        if self._entries.get(entry.key) is entry:
            del self._entries[entry.key]
        if entry.lent:
            entry.retired = True
        else:
            self._stop(entry, reason)

    def _stop(self, entry: _KeptServer, reason: str) -> None:
        entry.cancel_timer()
        if self._entries.get(entry.key) is entry:
            del self._entries[entry.key]
        log.info("MCP pool: closing kept %s (%s)", entry.key, reason)
        entry.owner.request_stop()
        task = entry.owner.task
        if not task.done():
            self._stopping.add(task)
            task.add_done_callback(self._stopping.discard)

    def _forget(self, entry: _KeptServer, task: asyncio.Task) -> None:
        entry.cancel_timer()
        if self._entries.get(entry.key) is entry:
            del self._entries[entry.key]
        if not task.cancelled() and task.exception() is not None:
            log.warning("MCP kept %s closed with an error: %s", entry.key, task.exception())

    async def close_all(self) -> None:
        if not self._bind_loop():
            return
        entries = list(self._entries.values())
        self._entries.clear()
        for entry in entries:
            entry.retired = True
            entry.cancel_timer()
            entry.owner.request_stop()
            self._stopping.add(entry.owner.task)
        tasks = list(self._stopping)
        if tasks:
            await await_cleanup_task(_wait_tasks(tasks), name="mcp-kept-close")


async def _wait_tasks(tasks: list[asyncio.Task]) -> None:
    await asyncio.gather(*tasks, return_exceptions=True)


_kept_servers = _KeptServers()


async def close_kept_servers() -> None:
    """Close every kept server and wait until each owner task has unwound."""
    await _kept_servers.close_all()


@dataclass
class McpPool:
    """Pool of MCP server handles with on-demand spawn support.

    Keyword-matched servers can be spawned eagerly via :meth:`spawn_eager`
    (warmup); any other configured server is spawned the moment Claude
    actually tries to call one of its tools via :meth:`call_tool`. The
    caller's :class:`AsyncExitStack` owns all spawned subprocesses, so
    every handle is torn down when the conversation finishes.

    With owner tasks (``MCP_OWNER_TASKS``, default on) each server lives in a
    ``_ServerOwner`` task; concurrent ``ensure_spawned`` calls for one key
    share that owner, and the caller's stack gets one callback that stops all
    owners and waits until each has unwound in its own task. With owner tasks
    off, the per-server ``_spawn_locks`` use a double-checked-locking pattern
    and the servers' contexts are entered into the caller's stack directly.

    With ``persist`` (and ``MCP_POOL_PERSIST``) the pool first borrows a kept
    server for an eligible key, and at close hands the eligible owners it
    called, with read-only calls only, over to ``_kept_servers`` instead of
    stopping them.
    """

    stack: AsyncExitStack
    available_configs: dict[str, dict]
    handles: dict[str, McpServerHandle] = field(default_factory=dict)
    _spawn_locks: dict[str, asyncio.Lock] = field(default_factory=dict)
    process_observer: ProcessObserver | None = None
    # Borrow kept servers and keep the eligible ones this turn called (issue
    # #151 B4, MCP_POOL_PERSIST). Only the turn entry point sets it; a kept
    # server is lent only for a key in this pool's available_configs.
    persist: bool = False
    _owners: dict[str, _ServerOwner] = field(
        default_factory=dict, init=False, repr=False
    )
    _owner_list: list[_ServerOwner] = field(
        default_factory=list, init=False, repr=False
    )
    _close_registered: bool = field(default=False, init=False, repr=False)
    _closing: bool = field(default=False, init=False, repr=False)
    _called: set[str] = field(default_factory=set, init=False, repr=False)
    _retired: set[str] = field(default_factory=set, init=False, repr=False)
    _borrowed: dict[str, _KeptServer] = field(
        default_factory=dict, init=False, repr=False
    )

    def __post_init__(self) -> None:
        # Snapshot the persistent override at pool construction. A command that
        # changes enablement does not mutate an already-running model turn.
        from services.mcp_control import filter_enabled_mcp_configs

        self.available_configs = filter_enabled_mcp_configs(self.available_configs)

    def _config_for(self, name: str) -> dict:
        cfg = self.available_configs.get(name)
        if cfg is None:
            raise KeyError(
                f"MCP server '{name}' not configured "
                f"(available: {list(self.available_configs)})"
            )
        return cfg

    async def ensure_spawned(
        self, name: str, *, reason: str = "lazy"
    ) -> McpServerHandle:
        """Return an existing handle or spawn the configured server.

        ``reason`` ("eager" / "lazy") only labels the spawn log line. A
        startup failure (including the startup timeout) is raised as a
        ``RuntimeError`` that names the server, so the tool loop reports a
        server that did not start rather than a slow tool.
        """
        if name in self.handles:
            kept = self._borrowed.get(name)
            if kept is not None and not kept.alive():
                # A borrowed server whose owner ended or whose child exited
                # is treated like a failed owner of this turn.
                self._drop_borrowed(name, "server exited")
            else:
                owner = self._owners.get(name)
                if owner is None or not owner.failed:
                    return self.handles[name]
                # Its owner ended after the server was ready: never hand out
                # the dead session again; the next call spawns a fresh one.
                log.warning(
                    "MCP server %s stopped during the turn; spawning it again", name
                )
                del self.handles[name]
        if not owner_tasks_enabled():
            return await self._ensure_spawned_inline(name, reason)
        owner = self._owners.get(name)
        if owner is None or owner.failed:
            if self._persist_active():
                found = await self._borrow_or_start(name, reason)
                if isinstance(found, McpServerHandle):
                    return found
                owner = found
            else:
                owner = self._start_owner(name, reason)
        # shield: a cancelled waiter must not cancel the spawn other waiters
        # share. The pool's close callback stops an unfinished spawn.
        try:
            handle = await asyncio.shield(owner.ready)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if owner.ready.cancelled() and current is not None and not current.cancelling():
                # The spawn was stopped (pool closing), not this waiter.
                raise RuntimeError(f"MCP server '{name}' spawn was stopped") from None
            raise
        except Exception as exc:
            # Server name and error type only: the original message can carry
            # the child's command line. The detail is in the owner's log line.
            raise RuntimeError(
                f"MCP server '{name}' failed to start ({type(exc).__name__})"
            ) from exc
        return self.handles.setdefault(name, handle)

    def _persist_active(self) -> bool:
        return self.persist and persist_enabled()

    def _register_close(self) -> None:
        if not self._close_registered:
            self.stack.push_async_callback(self._close_owners)
            self._close_registered = True

    def _start_owner(self, name: str, reason: str) -> _ServerOwner:
        if self._closing:
            raise RuntimeError(f"MCP pool is closing; not spawning '{name}'")
        cfg = self._config_for(name)
        self._register_close()
        owner = _ServerOwner(
            name,
            cfg,
            reason=reason,
            process_observer=self.process_observer,
            capture_process=(
                self._persist_active()
                and not _is_http(cfg)
                and _persist_eligible(name, cfg)
            ),
        )
        self._owners[name] = owner
        self._owner_list.append(owner)
        return owner

    async def _borrow_or_start(
        self, name: str, reason: str
    ) -> McpServerHandle | _ServerOwner:
        # One borrow-or-spawn decision per key: parallel calls of one turn
        # share the borrowed server or the one owner.
        async with self._spawn_locks.setdefault(name, asyncio.Lock()):
            if name in self.handles:
                return self.handles[name]
            owner = self._owners.get(name)
            if owner is not None and not owner.failed:
                return owner
            kept = await self._borrow_kept(name)
            if kept is not None:
                return self.handles.setdefault(name, kept.handle)
            return self._start_owner(name, reason)

    async def _borrow_kept(self, name: str) -> _KeptServer | None:
        cfg = self._config_for(name)  # unavailable or disabled: never lent
        if self._closing or not _persist_eligible(name, cfg):
            return None
        kept = _kept_servers.borrow(name, _config_fingerprint(cfg))
        if kept is None:
            return None
        try:
            await asyncio.wait_for(
                kept.handle.session.send_ping(), _KEPT_PING_TIMEOUT_S
            )
        except BaseException as exc:
            _kept_servers.give_back(kept, used=False, keep=False, reason="no ping")
            if not isinstance(exc, Exception):
                raise
            log.info(
                "MCP kept %s did not answer a ping (%s); spawning fresh",
                name,
                type(exc).__name__,
            )
            return None
        if self._closing:
            _kept_servers.give_back(kept, used=False, keep=True, reason="unused")
            return None
        self._register_close()
        self._borrowed[name] = kept
        log.info("MCP reused (kept): %s", name)
        return kept

    def _drop_borrowed(self, name: str, reason: str) -> None:
        """Stop using a borrowed server for the rest of the turn and close it.

        It leaves the registry, so the next call in this turn spawns fresh.
        """
        kept = self._borrowed.pop(name)
        if self.handles.get(name) is kept.handle:
            del self.handles[name]
        log.warning("MCP kept %s stopped during the turn; spawning it again", name)
        _kept_servers.give_back(kept, used=True, keep=False, reason=reason)

    def _server_lost(self, name: str, handle: McpServerHandle) -> bool:
        kept = self._borrowed.get(name)
        if kept is not None and kept.handle is handle:
            return not kept.alive()
        owner = self._owners.get(name)
        return owner is not None and owner.failed

    async def _close_owners(self) -> None:
        """Stop every owner and wait until each has unwound in its own task.

        With the persistent pool, borrowed servers go back and the eligible
        owners this turn called are handed over instead of stopped.
        """
        self._closing = True
        keep = self._persist_active() and self._may_keep()
        for name, kept in self._borrowed.items():
            _kept_servers.give_back(
                kept,
                used=name in self._called,
                keep=keep and name not in self._retired,
                reason="not kept",
            )
        self._borrowed.clear()
        owners = [
            owner for owner in self._owner_list
            if not (keep and self._hand_over(owner))
        ]
        for owner in owners:
            owner.request_stop()
        await await_cleanup_task(_wait_owners(owners), name="mcp-pool-close")

    def _may_keep(self) -> bool:
        if not (self._borrowed or self._called):
            return False
        return not _memory_blocks_keeping("not keeping this turn's servers")

    def _hand_over(self, owner: _ServerOwner) -> bool:
        name = owner.key
        if (
            self._owners.get(name) is not owner
            or name not in self._called
            or name in self._retired
            or not owner.ready.done()
            or owner.failed
        ):
            return False
        cfg = self.available_configs.get(name)
        if cfg is None or not _persist_eligible(name, cfg):
            return False
        return _kept_servers.adopt(
            name,
            _config_fingerprint(cfg),
            owner,
            owner.ready.result(),
            stdio=not _is_http(cfg),
        )

    async def _ensure_spawned_inline(self, name: str, reason: str) -> McpServerHandle:
        lock = self._spawn_locks.setdefault(name, asyncio.Lock())
        async with lock:
            if name in self.handles:  # double-checked locking
                return self.handles[name]
            cfg = self._config_for(name)
            started = time.monotonic()
            if self.process_observer is None:
                handle = await _spawn_one(self.stack, name, cfg)
            else:
                handle = await _spawn_one(
                    self.stack,
                    name,
                    cfg,
                    process_observer=self.process_observer,
                )
            _log_spawned(reason, name, handle, started)
            self.handles[name] = handle
            return handle

    async def spawn_eager(self, names: list[str]) -> None:
        """Warmup: spawn the listed servers up-front. Failures are non-fatal."""
        if not owner_tasks_enabled():
            for n in names:
                try:
                    await self.ensure_spawned(n, reason="eager")
                except Exception as exc:
                    log.error("MCP spawn (eager) failed for %s: %s", n, exc)
            return
        before = list(self.handles)
        results = await asyncio.gather(
            *(self.ensure_spawned(n, reason="eager") for n in names),
            return_exceptions=True,
        )
        for n, result in zip(names, results):
            if isinstance(result, Exception):
                log.error("MCP spawn (eager) failed for %s: %s", n, result)
            elif isinstance(result, BaseException):
                raise result
        # Handles are published in completion order; restore the order a
        # sequential warmup would give, because live tools are advertised in
        # handle order and that order is part of the cached prompt prefix.
        order = before + [n for n in names if n not in before]
        ordered = {k: self.handles[k] for k in order if k in self.handles}
        ordered.update(self.handles)
        self.handles.clear()
        self.handles.update(ordered)

    async def call_tool(self, qualified_name: str, args: dict) -> str:
        """Dispatch ``mcp__server__tool``; lazy-spawn the server if needed."""
        server, tool_name = _parse_qualified_tool_name(qualified_name)
        handle = await self.ensure_spawned(server)
        if (
            lazy_static_spawn_enabled()
            and handle.tools
            and handle.tools_complete
            and tool_name not in {getattr(t, "name", None) for t in handle.tools}
        ):
            # The model saw this tool in a static schema the live server no
            # longer lists (stale dump). Fail as an ordinary tool error.
            raise LookupError(
                f"MCP server '{server}' has no tool '{tool_name}' "
                "(the advertised schema is out of date)"
            )
        self._called.add(server)
        if not _read_only_call(qualified_name):
            # Only servers that served read-only calls (the parallel-safe list)
            # are kept: a write may leave state behind for the next turn.
            self._retired.add(server)
        try:
            return await _dispatch_tool_call(handle, tool_name, args)
        except BaseException as exc:
            # Failed, cancelled or timed out: the session state is unknown, so
            # the server is not kept past this turn. The call is not retried.
            self._retired.add(server)
            if not isinstance(exc, Exception):
                raise
            lost = _connection_lost(exc)
            if lost or self._server_lost(server, handle):
                kept = self._borrowed.get(server)
                if kept is not None and kept.handle is handle:
                    self._drop_borrowed(server, "connection lost")
                # Server name and error type only, as for a failed start;
                # transport errors often carry no text at all.
                raise RuntimeError(
                    f"MCP server '{server}' lost its connection during the call "
                    f"({type(exc).__name__}); the call was not retried"
                ) from exc
            raise


def _connection_lost(exc: Exception) -> bool:
    """The session's transport is gone (not an error the tool returned)."""
    if isinstance(
        exc, (anyio.ClosedResourceError, anyio.BrokenResourceError, anyio.EndOfStream)
    ):
        return True
    return isinstance(exc, McpError) and exc.error.code == CONNECTION_CLOSED


def kill_orphan_mcp_processes() -> int:
    """Compatibility no-op; global MCP process discovery is prohibited.

    Exact observer handles are owned by ``managed_stdio_client`` and their
    ``AsyncExitStack``. A synchronous process-wide sweep cannot prove that an
    unregistered process belongs to this caller, so it must not signal one.
    """
    return 0
