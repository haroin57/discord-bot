"""Read-only MCP tools that may run in parallel, and per-tool timeouts.

Issue #151 B3. ``tool_loop.py`` is pinned by the release-gate manifest, so
the lists, flags and limits live here and that file only calls
:func:`is_parallel_mcp_tool`. The per-server cap and the per-tool timeout wrap
the MCP call itself (:func:`call_mcp_limited`, used by the turn's tool
executor), so they also cover the text-form rescue path.
"""

import asyncio
import os
from collections.abc import Awaitable, Callable
from typing import TypeVar

from config import TOOL_CALL_TIMEOUT_S
from services.claude_api.mcp_client import owner_tasks_enabled

_T = TypeVar("_T")

# MCP tools that only read, as EXACT qualified names. Never match by server
# prefix: the static schemas carry no readOnlyHint and the live x-scraper
# server also exposes delete tools. Every name exists in
# STATIC_MCP_TOOL_SCHEMAS (pinned by a test); anything unlisted (playwright,
# realestate, nature-remo, scholarly, mem0 add/delete, ...) stays serial.
CONCURRENCY_SAFE_MCP_TOOLS = frozenset({
    "mcp__brave-search__brave_web_search",
    "mcp__brave-search__brave_local_search",
    "mcp__brave-search__brave_video_search",
    "mcp__brave-search__brave_image_search",
    "mcp__brave-search__brave_news_search",
    "mcp__brave-search__brave_summarizer",
    "mcp__x-scraper__search_x",
    "mcp__x-scraper__get_x_trends",
    "mcp__x-scraper__get_tweet",
    "mcp__x-scraper__search_x_with_trends",
    "mcp__yfj-quote__get_quote",
    "mcp__yfj-quote__search_ticker",
    "mcp__yfj-quote__get_price_history",
    "mcp__yfj-quote__get_fisco_vi_news",
    "mcp__nikkei-indexes__get_index_history",
    "mcp__nikkei-indexes__check_vi_signal",
    "mcp__nikkei-indexes__list_known_indexes",
    "mcp__polymarket__search_markets",
    "mcp__polymarket__get_market",
    "mcp__polymarket__get_market_history",
    "mcp__minkabu-fx__get_orderbook",
    "mcp__minkabu-fx__get_positions",
    "mcp__minkabu-fx__list_instruments",
    "mcp__minkabu-fx__analyze_orderbook",
    "mcp__context7__resolve-library-id",
    "mcp__context7__query-docs",
    "mcp__google-maps__maps_geocode",
    "mcp__google-maps__maps_reverse_geocode",
    "mcp__google-maps__maps_search_places",
    "mcp__google-maps__maps_place_details",
    "mcp__google-maps__maps_distance_matrix",
    "mcp__google-maps__maps_elevation",
    "mcp__google-maps__maps_directions",
    "mcp__mem0__search",
    "mcp__mem0__list_all",
    "mcp__mem0__query_observations",
    "mcp__mem0__daily_summary",
})

# Concurrent calls per MCP server in one turn. The default comes from
# TOOL_PARALLEL_MCP_PER_SERVER (4); this map lowers it for servers that scrape
# with shared state or sit behind a strict API rate limit. The smaller of the
# two wins. TOOL_PARALLEL_MCP_CAP_<SERVER> (upper case, "-" as "_", e.g.
# TOOL_PARALLEL_MCP_CAP_BRAVE_SEARCH=2) replaces one server's entry here.
# brave-search is 1 because the plan's per-second limit is not verified.
_MCP_PER_SERVER_CAP_OVERRIDES = {"x-scraper": 2, "brave-search": 1}

# Per-tool ceilings below the global tool timeout. The effective timeout is
# min(global, override) and counts only the call itself, not the time spent
# waiting for a per-server slot. The MCP client sends no cancel to the server,
# so a timed-out x-scraper search keeps scraping server-side.
# TOOL_TIMEOUT_OVERRIDES_DISABLED=1 restores the single global timeout.
TOOL_TIMEOUT_OVERRIDES: dict[str, float] = {
    "mcp__x-scraper__search_x": 120,
}


def mcp_parallel_enabled() -> bool:
    """TOOL_PARALLEL_MCP (default "1") lets CONCURRENCY_SAFE_MCP_TOOLS join the
    parallel batches; "0" keeps every MCP call serial. MCP_OWNER_TASKS=0 also
    keeps them serial: without owner tasks a lazy spawn inside a gather child
    would close its session from the wrong task."""
    return os.environ.get("TOOL_PARALLEL_MCP", "1") == "1" and owner_tasks_enabled()


def is_parallel_mcp_tool(name: str) -> bool:
    return name in CONCURRENCY_SAFE_MCP_TOOLS and mcp_parallel_enabled()


def _env_int(name: str) -> int | None:
    try:
        return int(os.environ[name])
    except (KeyError, ValueError):
        return None


def mcp_server_cap(server: str) -> int:
    cap = _env_int("TOOL_PARALLEL_MCP_PER_SERVER")
    if cap is None:
        cap = 4
    own = _env_int("TOOL_PARALLEL_MCP_CAP_" + server.upper().replace("-", "_"))
    if own is None:
        own = _MCP_PER_SERVER_CAP_OVERRIDES.get(server, cap)
    return max(1, min(cap, own))


def mcp_server_limiter() -> Callable[[str], asyncio.Semaphore | None]:
    """Return ``limit(tool_name)`` for one turn.

    Calls to one MCP server share a semaphore; other tools get ``None``.
    """
    semaphores: dict[str, asyncio.Semaphore] = {}

    def limit(tool_name: str) -> asyncio.Semaphore | None:
        parts = tool_name.split("__", 2)
        if not tool_name.startswith("mcp__") or len(parts) != 3:
            return None
        server = parts[1]
        if server not in semaphores:
            semaphores[server] = asyncio.Semaphore(mcp_server_cap(server))
        return semaphores[server]

    return limit


class McpToolNotRun(RuntimeError):
    """The call never got a slot on its server before the tool backstop."""


class McpToolTimeout(RuntimeError):
    """The call ran past its own timeout after it got a slot.

    Not a ``TimeoutError``: the loop's backstop handler would report the
    backstop's limit instead of this one.
    """


async def call_mcp_limited(
    limit: Callable[[str], asyncio.Semaphore | None],
    tool_name: str,
    call: Callable[[], Awaitable[_T]],
    *,
    backstop_s: float | None = None,
) -> _T:
    """Run ``call()`` in a per-server slot, then under the per-tool timeout.

    The tool loop already bounds the whole call with ``TOOL_CALL_TIMEOUT_S``
    (``backstop_s``), queueing included. The per-tool timeout starts only once
    a slot is held; a tool without an override gets the backstop itself, so
    for it the loop's backstop still counts the queue. Queueing stops a
    little before the backstop, so a call that never ran says so instead of
    reporting the backstop's timeout. Only this function's own deadline
    becomes ``McpToolTimeout``; a ``TimeoutError`` raised by ``call()``
    itself propagates unchanged. A slot is released on every exit, including
    timeout and cancellation; a call that never got one releases nothing.
    """
    if backstop_s is None:
        backstop_s = TOOL_CALL_TIMEOUT_S
    slot = limit(tool_name)
    if slot is not None:
        queue_s = backstop_s - min(1.0, backstop_s / 10)
        try:
            await asyncio.wait_for(slot.acquire(), queue_s)
        except TimeoutError:
            raise McpToolNotRun(
                f"{tool_name} did not run: no free slot on its server "
                f"within {queue_s:g}s"
            ) from None
    try:
        timeout_s = tool_timeout_s(tool_name, backstop_s)
        deadline = asyncio.timeout(timeout_s)
        try:
            async with deadline:
                return await call()
        except TimeoutError:
            if not deadline.expired():
                raise  # raised inside the call, not by our deadline
            raise McpToolTimeout(f"{tool_name} timed out after {timeout_s:g}s") from None
    finally:
        if slot is not None:
            slot.release()


def tool_timeout_s(tool_name: str, default_s: float) -> float:
    if os.environ.get("TOOL_TIMEOUT_OVERRIDES_DISABLED", "0") == "1":
        return default_s
    override = TOOL_TIMEOUT_OVERRIDES.get(tool_name)
    return default_s if override is None else min(default_s, override)
