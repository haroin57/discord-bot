"""Read-only MCP tools that may run in parallel, and per-tool timeouts.

Issue #151 B3. ``tool_loop.py`` and ``tool_execution.py`` are pinned by the
release-gate manifest, so the lists, flags and limits live here and those
files only call :func:`is_parallel_mcp_tool` and :func:`tool_timeout_s`. The
per-server cap wraps the MCP call itself (:func:`mcp_server_limiter`, used by
the turn entry point), so it also covers the text-form rescue path.
"""

import asyncio
import contextlib
import os

from services.claude_api.mcp_client import owner_tasks_enabled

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
# with shared state. The smaller of the two wins.
_MCP_PER_SERVER_CAP_OVERRIDES = {"x-scraper": 2}

# Per-tool ceilings below the global tool timeout. The effective timeout is
# min(global, override). The MCP client sends no cancel to the server, so a
# timed-out x-scraper search keeps scraping server-side.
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


def mcp_server_cap(server: str) -> int:
    try:
        cap = int(os.environ.get("TOOL_PARALLEL_MCP_PER_SERVER", "4"))
    except ValueError:
        cap = 4
    cap = min(cap, _MCP_PER_SERVER_CAP_OVERRIDES.get(server, cap))
    return max(1, cap)


def mcp_server_limiter():
    """Return ``limit(tool_name)`` for one turn: an async context manager.

    Calls to one MCP server share a semaphore; other tools are not limited.
    """
    semaphores: dict[str, asyncio.Semaphore] = {}

    def limit(tool_name: str):
        parts = tool_name.split("__", 2)
        if not tool_name.startswith("mcp__") or len(parts) != 3:
            return contextlib.nullcontext()
        server = parts[1]
        if server not in semaphores:
            semaphores[server] = asyncio.Semaphore(mcp_server_cap(server))
        return semaphores[server]

    return limit


def tool_timeout_s(tool_name: str, default_s: float) -> float:
    if os.environ.get("TOOL_TIMEOUT_OVERRIDES_DISABLED", "0") == "1":
        return default_s
    override = TOOL_TIMEOUT_OVERRIDES.get(tool_name)
    return default_s if override is None else min(default_s, override)
