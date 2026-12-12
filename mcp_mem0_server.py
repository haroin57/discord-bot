"""MCP server wrapping the Mem0 long-term memory store used by the Discord bot.

Exposes Mem0 search/add/list/delete as MCP tools so Claude Code can read and
write the same ChromaDB that かなえ Discord bot uses. Default user_id is
hardcoded to 先輩's Discord ID so記憶がそのまま共有される。

Reuses discord-bot's services.mem0 which handles OAuth + config.
"""

import asyncio
import inspect
import logging
import os
import re
import sys

# Discord snowflake IDs are 17-19 digits today and can grow to 22 within the
# 64-bit unsigned range. Accept that range as the user_id format gate so we
# don't let arbitrary strings flow into the Mem0 user-key dimension.
_USER_ID_PATTERN = re.compile(r"[0-9]{15,22}")

# Upper bound on per-call limit so a caller cannot ask for a 999999-row
# result that exhausts memory and stalls the MCP server.
_MAX_LIMIT = 500


def _validated_user_id(user_id: str) -> str:
    """Reject malformed user_id strings before they reach Mem0."""
    if not isinstance(user_id, str) or not _USER_ID_PATTERN.fullmatch(user_id):
        raise ValueError("invalid user_id (expected 15-22 digit Discord snowflake)")
    return user_id


def _clamped_limit(limit: int) -> int:
    """Clamp limit into [1, _MAX_LIMIT]."""
    try:
        n = int(limit)
    except (TypeError, ValueError, OverflowError):
        return 1
    return max(1, min(n, _MAX_LIMIT))

# Ensure discord-bot root is on path so we can import services.*
_BOT_DIR = os.path.dirname(os.path.abspath(__file__))
if _BOT_DIR not in sys.path:
    sys.path.insert(0, _BOT_DIR)

# Load .env (OPENAI_API_KEY etc.)
from dotenv import load_dotenv  # noqa: E402

load_dotenv(os.path.join(_BOT_DIR, ".env"))

# Don't refresh OAuth in this subprocess. The parent (Discord bot) owns
# the refresh schedule; if both ends refresh independently, the child's
# refresh invalidates the parent's in-flight access token and causes 401
# Unauthorized on the next API call. We re-read from disk via
# ensure_valid_token() to pick up tokens rotated by the parent.
# MUST be set before any `services.oauth_manager` import.
os.environ["OAUTH_NO_REFRESH"] = "1"

from mcp.server.fastmcp import FastMCP  # noqa: E402
from pydantic import StrictFloat, StrictInt, StrictStr  # noqa: E402

from services.mem0 import (  # noqa: E402
    add_memories,
    delete_memory,
    get_all_memories,
    search_memories,
    search_memories_smart,
)
from services.mem0.api_contracts import contracts  # noqa: E402
try:
    from services.mem0.format import ASSOC_PREFIX  # noqa: E402
except ImportError:
    # With MEM0_ALPHA_ENABLED=1, services.mem0.format is an alias of
    # llm_mem0.format, which has no retrieval-v1 associates and so no prefix.
    # Keep the marker identical to services/mem0/format.py.
    ASSOC_PREFIX = "関連: "
from services.memory_policy import get_memory_policy  # noqa: E402

# Log to stderr only — stdout is reserved for MCP protocol
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s mem0-mcp: %(message)s",
    stream=sys.stderr,
)
log = logging.getLogger("mem0-mcp")

# 先輩のDiscord ID — Mem0はuser_idでレコードを分けるので、
# Discord botとClaude Codeで同じIDを使えば記憶を共有できる
DEFAULT_USER_ID = "573489206240870410"


class _PermissionDenied(ValueError):
    """Raised when a call targets a user_id outside this instance's allow-list.

    Subclasses ValueError so the existing per-tool ``except ValueError`` guards
    turn it into a rejection string instead of crashing the tool.
    """


def _configured_allowed_user_ids() -> frozenset[str]:
    """Namespaces this MCP instance may read/write/delete.

    The MCP transport (stdio, or shared streamable-http bound to 127.0.0.1)
    carries NO caller identity, so a model-supplied ``user_id`` argument is not
    proof of ownership. We therefore pin — at process start — the set of
    user_ids this instance is permitted to touch:

      - Default: ``{DEFAULT_USER_ID}`` — the single-owner deployment かなえ/先輩
        run, where every legitimate caller operates on 先輩's namespace.
      - Override: ``MEM0_MCP_ALLOWED_USER_IDS`` (comma/space separated
        snowflakes) for an explicit multi-owner host.

    Any tool call whose target user_id is not in this set is rejected before it
    can reach the store, closing the cross-tenant read/add/list/delete path
    (F-w2-04 / F-w3-04) where a shared-daemon consumer (e.g. ignite-codex)
    passed an arbitrary victim snowflake to these ownership-less tools. This is
    defence-in-depth alongside the systemd / loopback-bind isolation.
    """
    ids = {DEFAULT_USER_ID}
    for token in re.split(r"[,\s]+", os.environ.get("MEM0_MCP_ALLOWED_USER_IDS", "")):
        token = token.strip()
        if not token:
            continue
        if _USER_ID_PATTERN.fullmatch(token):
            ids.add(token)
        else:
            log.warning(
                "Ignoring malformed id in MEM0_MCP_ALLOWED_USER_IDS: %r", token
            )
    return frozenset(ids)


_ALLOWED_USER_IDS = _configured_allowed_user_ids()
# Returned to the model as "(rejected: ...)". Names the cause so a denial is
# diagnosable without the server log (issue #102); never lists allowed ids.
_ALLOW_LIST_DENIAL = (
    "permission denied: user_id not in this MCP instance's allow-list "
    "(MEM0_MCP_ALLOWED_USER_IDS)"
)


def _authorized_user_id(user_id: str) -> str:
    """Validate format AND authorize the namespace against the allow-list.

    Unlike :func:`_validated_user_id` (format gate only), this binds the call to
    the set of namespaces this instance may touch, so a caller cannot cross
    tenants by passing another user's snowflake.
    """
    user_id = _validated_user_id(user_id)
    if user_id not in _ALLOWED_USER_IDS:
        log.warning(
            "mem0 MCP: rejecting cross-tenant access to user_id=%s (not allow-listed)",
            user_id,
        )
        raise _PermissionDenied(_ALLOW_LIST_DENIAL)
    return user_id


def _format_for_mcp(memories: list[dict], limit: int | None = None, *, details: bool = False,
                    include_ids: bool = False) -> str:
    """MCP-safe formatter without bracketed boundary markers.

    The previous formatter used "[Mem0 — ...]" / "[End of Mem0 memories]"
    which Claude's CLI sometimes interpreted as a stop boundary, causing
    the assistant to halt after receiving the tool result.
    """
    from services.mem0.format import _scrub_fact_text, _fact_meta_suffix
    lines = []
    for m in memories:
        text = m.get("memory", m.get("text", ""))
        if text:
            suffix = _fact_meta_suffix(m) if details else ""
            if (details or include_ids) and m.get("id"):
                suffix += f" [id={_scrub_fact_text(str(m['id'])[:120])}]"
            if details:
                metadata = m.get("metadata") or {}
                if isinstance(metadata, dict):
                    for key in ("source", "source_timestamp", "source_message_ids", "source_quote", "derived_from"):
                        if metadata.get(key):
                            value = str(metadata[key])
                            value = value[:400] + ("…" if len(value) > 400 else "")
                            suffix += f" [{key}={_scrub_fact_text(value).replace(chr(10), ' ')}]"
            text = str(text)
            bounded_text = text[:4000] + ("…" if len(text) > 4000 else "")
            # Retrieval v1 associates are linked to the direct hits, not matched
            # by the query; mark them the same way the prompt formatter does.
            prefix = ASSOC_PREFIX if m.get("_assoc") else ""
            lines.append(f"- {prefix}{_scrub_fact_text(bounded_text)}{suffix}")
    if limit is not None and len(lines) > limit:
        truncated = len(lines) - limit
        lines = lines[:limit]
        lines.append(f"(+{truncated} more — narrow your query to see them)")
    return contracts.bound_output("\n".join(lines)) if lines else ""


async def _strict_listing(user_id, *, limit=None):
    """Use alpha's failure distinction without masking legacy provider errors."""
    parameters = inspect.signature(get_all_memories).parameters
    supports_strict = "strict" in parameters or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters.values())
    kwargs = {"user_id": user_id}
    if limit is not None:
        kwargs["limit"] = limit
    if supports_strict:
        kwargs["strict"] = True
    result = await get_all_memories(**kwargs)
    if not isinstance(result, list) or any(not isinstance(row, dict) for row in result):
        raise RuntimeError("invalid memory listing response")
    return result


def _retrieval_v1_enabled() -> bool:
    """True when the active services.mem0.search implements v1 and has it on.

    ``MEM0_RETRIEVAL_MODE=v1`` only changes ``search_memories_smart(rerank=False)``;
    plain ``search_memories`` never reaches v1, so the plain MCP path has to
    route there explicitly. Under Mem0 alpha the probe is absent and the plain
    path is unchanged.
    """
    try:
        from services.mem0 import search as search_module
    except Exception:
        return False
    probe = getattr(search_module, "retrieval_v1_enabled", None)
    try:
        return bool(probe()) if callable(probe) else False
    except Exception:
        return False


def _policy_memories(rows, user_id, *, query="", include_explicit=True):
    """Apply the explicit memory ledger to backend rows.

    A shared MCP process has no authenticated private Discord audience, so it
    returns shared/legacy records only: private/case-scoped, superseded and
    retracted records are filtered out. Backend rows adopted into the ledger are
    replaced by their ledger version. An LLM tool argument cannot unlock
    private records; private inspection uses the authenticated Discord command.
    ``include_explicit=False`` skips appending the ledger's own records (used by
    later ``list_all`` pages, which would otherwise repeat them on every page).
    """
    policy = get_memory_policy()
    filtered = policy.filter_memories(rows or [], user_id, is_private=False)
    adopted = {row.get("external_id") for row in policy._all() if row["owner_id"] == str(user_id)}
    filtered = [row for row in filtered if row.get("id") not in adopted]
    if not include_explicit:
        return filtered
    explicit = policy.recall(user_id, is_private=False, query=query)
    seen = {row.get("id") for row in filtered if row.get("id")}
    return filtered + [row for row in explicit if row["id"] not in seen]


mcp = FastMCP("mem0")


@mcp.tool()
async def search(
    query: str, limit: StrictInt = 5,
    user_id: str = DEFAULT_USER_ID, smart: bool = False,
    as_of: str = "", channel_id: str = "", details: bool = False,
    mode: str | None = None,
) -> str:
    """Semantic search against the shared Mem0 long-term memory.

    Returns a formatted block of relevant memories for the given query.
    Use this when you want to recall facts about 先輩 (preferences,
    past decisions, ongoing projects, personal details).

    Plain vector search is the default. Pass `smart=True` for the higher-cost
    pipeline that (1) rewrites the query into canonical-keyword variants via
    Haiku, (2) runs multi-query parallel search, and (3) LLM-reranks the
    merged candidates. Smart mode adds ~1-3 s of latency from two extra Haiku
    round-trips; enable it only when default search misses what you need.

    Each returned memory carries a `metadata` dict. Notable fields:
      - category / subcategory / tags : taxonomy from extract.py
      - importance (1-5) : reinforced by +1 on each duplicate hit
      - tier (0=Live, 1=Hot, 2=Warm, 3=Cold) : weekly_compact decay state
      - mention_count : Hebbian counter, bumped when a duplicate is ingested
      - reinforced_at (list[int]) / last_reinforced_at : reinforcement history
      - value_class : noise/transient/preference/decision/knowledge/episodic
      - created_at / created_at_unix : ingest time (when present)

    Args:
        query: Natural language query describing what you want to recall.
        limit: Max number of memories to return (default 5).
        user_id: Mem0 user key. Defaults to 先輩's Discord ID so results
            are shared with the Discord bot. Must be allow-listed for this
            instance (see MEM0_MCP_ALLOWED_USER_IDS); a non-allow-listed
            namespace is rejected with "permission denied: user_id not in this
            MCP instance's allow-list (MEM0_MCP_ALLOWED_USER_IDS)".
        smart: When True, use rewriting+reranking pipeline. Adds ~2 Haiku
            calls of latency in exchange for higher hit rate. Default: False.
        as_of: Optional timezone-aware ISO8601 time for alpha historical/future
            validity search. This explicit hybrid mode takes precedence over smart.
        channel_id: Optional conversation scope, without changing user ownership.
        details: Include memory IDs and available condition/time/source metadata.
        mode: Explicit vector/hybrid/smart. Omitted preserves smart/default; as_of takes precedence.
    """
    try:
        user_id = _authorized_user_id(user_id)
        contracts.validate_input_text(query=query)
        channel_id = contracts.identifier(channel_id, "channel_id")
        selected_mode = contracts.search_mode(mode, smart)
    except ValueError as e:
        return f"(rejected: {e})"
    limit = _clamped_limit(limit)
    scope_kwargs = {"current_channel_id": channel_id} if channel_id else {}
    try:
        if as_of:
            from services.mem0 import search as search_module
            temporal_search = getattr(search_module, "search_memories_at_time", None)
            if temporal_search is None:
                return "(rejected: time-specific search requires Mem0 alpha)"
            memories = await temporal_search(query, user_id, as_of, limit=limit, **scope_kwargs)
        elif selected_mode == "hybrid":
            from services.mem0 import search as search_module
            hybrid = getattr(search_module, "search_memories_hybrid", None)
            if hybrid is None:
                return "(rejected: hybrid search requires Mem0 alpha)"
            memories = await hybrid(query=query, user_id=user_id, limit=limit, **scope_kwargs)
        elif selected_mode == "smart":
            memories = await search_memories_smart(query=query, user_id=user_id, limit=limit, **scope_kwargs)
        elif _retrieval_v1_enabled():
            # MEM0_RETRIEVAL_MODE=v1: the plain path is the v1 pipeline
            # (vector+BM25 fusion + up to 2 "関連: " associates, no LLM).
            memories = await search_memories_smart(
                query=query, user_id=user_id, limit=limit,
                rewrite=False, rerank=False, include_core=False, **scope_kwargs,
            )
        else:
            memories = await search_memories(query=query, user_id=user_id, limit=limit, **scope_kwargs)
    except ValueError:
        return "(rejected: invalid search parameters)"
    except Exception:
        return "(mem0 search failed: store or retrieval unavailable)"
    try:
        memories = _policy_memories(memories, user_id, query=query)
    except Exception:
        return "(memory policy unavailable; no unfiltered records returned)"
    if not memories:
        return contracts.bound_output(f"(no memories found for query: {query!r})")
    return _format_for_mcp(memories, details=details)


@mcp.tool()
async def add(
    user_message: str,
    assistant_message: str,
    user_id: str = DEFAULT_USER_ID,
    context: str = "",
    request_id: str | None = None,
    source_id: str | None = None,
    source_message_ids: list[str] | None = None,
    source_author_id: str | None = None,
    source_timestamp: StrictInt | StrictFloat | StrictStr | None = None,
    channel_id: str | None = None,
    valid_from: StrictInt | StrictFloat | StrictStr | None = None,
    valid_to: StrictInt | StrictFloat | StrictStr | None = None,
) -> str:
    """Store a conversation turn so Mem0 can extract new long-term facts.

    Mem0's LLM extractor (Claude Haiku via OAuth) will distill durable
    facts from the exchange and store them keyed by user_id.

    For richer extraction, pass recent conversation context (e.g. the
    last few messages in the thread) via the `context` parameter. This
    helps Mem0 pick up facts that only make sense in context.

    Args:
        user_message: The user's message text.
        assistant_message: The assistant's reply text.
        user_id: Mem0 user key (default: 先輩's Discord ID). Must be
            allow-listed for this instance (see MEM0_MCP_ALLOWED_USER_IDS);
            a non-allow-listed namespace is rejected with "permission denied:
            user_id not in this MCP instance's allow-list ...".
        context: Optional recent conversation context to prepend.
            Include the last few messages leading up to this exchange
            so Mem0's extractor can understand the full conversational flow.
        request_id: Stable event ID; reuse on retries with identical input.
        source_id: Explicit source reference; never inferred from message text.
        source_message_ids: Up to 100 explicit references of at most 256 characters.
        source_author_id: Provenance only; does not change the user_id owner.
        source_timestamp: Observation time as Unix seconds or timezone-aware ISO8601.
        channel_id: Original conversation scope identifier.
        valid_from: Explicit effective start as Unix seconds or timezone-aware ISO8601.
        valid_to: Explicit effective end, not earlier than valid_from.
    """
    try:
        user_id = _authorized_user_id(user_id)
        contracts.validate_input_text(user_message=user_message, assistant_message=assistant_message, context=context)
        metadata = contracts.provenance_metadata(request_id=request_id, source_id=source_id,
            source_message_ids=source_message_ids, source_author_id=source_author_id,
            source_timestamp=source_timestamp, channel_id=channel_id, valid_from=valid_from, valid_to=valid_to)
    except ValueError as e:
        return f"(rejected: {e})"
    msgs: list[dict[str, str]] = []
    if context:
        msgs.append({
            "role": "system",
            "content": (
                "[Recent conversation context]\n"
                + context
                + "\n[End of context]"
            ),
        })
    msgs.append({"role": "user", "content": user_message})
    msgs.append({"role": "assistant", "content": assistant_message})
    try:
        result = await add_memories(msgs, user_id=user_id, **({"metadata": metadata} if metadata else {}))
    except Exception:
        return "(mem0 add failed: verify the result and retry with the same request_id)"
    outcome = contracts.classify_add_outcome(result)
    if outcome.status != "ok":
        return "(mem0 add failed: " + contracts.add_failure(outcome, result, request_id) + ")"
    return f"stored {outcome.stored} new memories for user={user_id}"


@mcp.tool()
async def list_all(user_id: str = DEFAULT_USER_ID, limit: StrictInt = 50,
                   offset: StrictInt = 0, details: bool = False) -> str:
    """List memories Mem0 holds for the given user (truncated to `limit`).

    Use `search` for targeted lookups — list_all is for sampling/overview.

    Each memory's `metadata` dict has the same shape as `search` returns
    (category, importance, tier, mention_count, reinforced_at, value_class,
    created_at_unix, …). See the `search` docstring for definitions.

    Args:
        user_id: Mem0 user key (default: 先輩's Discord ID). Must be
            allow-listed for this instance (see MEM0_MCP_ALLOWED_USER_IDS);
            a non-allow-listed namespace is rejected with "permission denied:
            user_id not in this MCP instance's allow-list ...".
        limit: Max number of memories to return (default 50). The full
            count is huge; raise this only when you really need it.
        offset: Rows to skip, 0..10000; enumeration is not a snapshot.
        details: Include bounded condition/time/source metadata. IDs are always included.
    """
    try:
        user_id = _authorized_user_id(user_id)
        offset = contracts.page_offset(offset)
    except ValueError as e:
        return f"(rejected: {e})"
    limit = _clamped_limit(limit)
    # Pass `limit` down to ChromaDB instead of fetching the full collection
    # and slicing in Python. With ~860+ memories the prior behavior allocated
    # the full list before discarding most of it; this stops the underlying
    # query early.
    try:
        memories = (await _strict_listing(user_id, limit=limit + offset))[offset:]
    except Exception:
        return "(mem0 list failed: store unavailable or enumeration failed)"
    try:
        memories = _policy_memories(memories, user_id, include_explicit=offset == 0)
    except Exception:
        return "(memory policy unavailable; no unfiltered records returned)"
    if not memories:
        return f"(no memories stored for user={user_id})"
    return _format_for_mcp(memories, limit=limit, details=details, include_ids=True)


@mcp.tool()
async def delete(memory_id: str, user_id: str = DEFAULT_USER_ID) -> str:
    """Delete a specific memory by its Mem0 ID.

    Authorization is enforced in two layers, because the MCP transport carries
    no caller identity and cannot itself prove who is asking:

    1. ``user_id`` must be in this instance's allow-list (see
       ``_configured_allowed_user_ids``). A caller cannot delete in a namespace
       this server was not started for. By default that is only 先輩's.
    2. ``memory_id`` must already exist in that (authorized) user_id's
       namespace; otherwise the delete is refused. This prevents deleting a
       record that belongs to a *different* allow-listed namespace by guessing
       its id, since the underlying ``delete_memory`` resolves by id alone.

    Note: this binds deletion to the instance's configured owner(s), not to a
    per-request caller identity — that distinction cannot exist on an
    unauthenticated local transport.

    Args:
        memory_id: The memory ID returned by `list_all` or `search`.
        user_id: Target Mem0 namespace. Must be allow-listed for this instance
            (defaults to 先輩's Discord ID) and must own `memory_id`.
    """
    try:
        user_id = _authorized_user_id(user_id)
        memory_id = contracts.identifier(memory_id, "memory_id", required=True)
    except ValueError as e:
        return f"(rejected: {e})"

    # Confirm the target memory_id exists in the (already allow-listed) user_id's
    # namespace before deleting — delete_memory resolves by id alone, so this
    # keeps a caller from reaching another allow-listed namespace's records.
    try:
        user_memories = await _strict_listing(user_id)
    except Exception:
        return "(mem0 delete failed: store unavailable; ownership could not be verified)"
    owned_ids = {m.get("id") for m in user_memories if m.get("id")}
    if memory_id not in owned_ids:
        return "permission denied"

    try:
        ok = await delete_memory(memory_id)
    except Exception:
        return "(mem0 delete failed: verify the store before retrying)"
    from services.mem0.format import _scrub_fact_text
    safe_id = _scrub_fact_text(memory_id)
    return f"deleted {safe_id}" if ok else f"delete failed for {safe_id}"


@mcp.tool()
async def fact_history(attribute: str, user_id: str = DEFAULT_USER_ID, limit: StrictInt = 50) -> str:
    """Review bounded attribute correction lineage, with IDs and effective times.

    This is a derived projection, not a complete snapshot of canonical memory.
    Disabled/unavailable lineage is reported separately from a missing history.
    """
    try:
        user_id = _authorized_user_id(user_id)
        attribute = contracts.identifier(attribute, "attribute", required=True)
    except ValueError as exc:
        return f"(rejected: {exc})"
    limit = _clamped_limit(limit)
    from services.mem0 import fact_store
    if "strict" not in inspect.signature(fact_store.get_history).parameters:
        return "(rejected: verified fact history requires Mem0 alpha)"
    from llm_mem0.settings import settings
    if not settings.MEM0_FACT_STORE_ENABLED:
        return "(fact history unavailable: disabled; memories may still exist)"
    try:
        rows = await asyncio.to_thread(fact_store.get_history, user_id, attribute, limit, strict=True)
    except Exception:
        return "(fact history unavailable: store failed)"
    from services.mem0.format import _scrub_fact_text
    return contracts.details_json("untrusted_fact_history", rows, _scrub_fact_text)


# ---------------------------------------------------------------------------
# Observation log — numeric time series (体重・食事kcal/栄養素・歩数) kept
# OUTSIDE Mem0 in its own SQLite store (services/observations.py). Whose rows
# a call may touch is decided by services/observation_scope.py from the
# process env (stdio child stamped by the bot) or the X-Kanae-Obs-Speaker
# header (shared HTTP daemon, stamped per Codex app-server), never by the
# model-supplied user_id alone.
# ---------------------------------------------------------------------------
from typing import Any  # noqa: E402

from mcp.server.fastmcp import Context  # noqa: E402

from services import observation_tools as _obs  # noqa: E402
from services.observation_scope import SPEAKER_HEADER as _OBS_SPEAKER_HEADER  # noqa: E402


def _obs_header_speaker(ctx: "Context | None") -> str | None:
    """The speaker header of the current HTTP request (None on stdio or when absent)."""
    if ctx is None:
        return None
    try:
        request = ctx.request_context.request
    except Exception:  # outside a request
        return None
    headers = getattr(request, "headers", None)
    if headers is None:
        return None
    value = headers.get(_OBS_SPEAKER_HEADER)
    return None if value is None else str(value)


async def log_observation(
    metric: str,
    # Fields that can carry a health value take any JSON ("73.9", "73.9kg", a
    # list of foods): a bad one is rejected by the observation code without
    # echoing it, never by argument/schema validation, whose message quotes
    # the input (and the bot journals it when it validates against this
    # schema, e.g. once this live handle is advertised).
    value: Any = None,
    unit: str = "",
    basis: str = "",
    observed_date: str = "",
    meal_slot: str | None = None,
    item: Any = None,
    value_low: Any = None,
    value_high: Any = None,
    inputs: Any = "",
    method: str = "",
    supersedes: str = "",
    retract: bool = False,
    user_id: str = "",
    source_msg_id: str = "",
    ctx: Context | None = None,
) -> str:
    """Record one number the user reported about themselves (time series, not a Mem0 fact).

    Call once per number when the user states their body weight, body fat,
    meal energy (kcal), protein/fat/carbs (g) or step count. Do not store
    these with `add`. Retries of the same message are deduplicated.

    Args:
        metric: weight | body_fat | kcal | protein | fat | carbs | steps
            (other snake_case names allowed with an explicit unit).
        value: The number, in the metric's unit (kg, %, kcal, g, 歩); convert first.
        unit: Optional; must match the metric's unit.
        basis: user_stated (default; the user said the number) | label (from a
            nutrition label/package) | estimate (you estimated it — then pass
            inputs, method and preferably value_low/value_high).
        observed_date: YYYY-MM-DD (JST), or today/yesterday/一昨日 counted from
            the day the user's message was sent. Default: that day. One
            message may log the same metric for several days.
        meal_slot: breakfast | lunch | dinner | snack (meal metrics only).
        item: Food name for per-item rows. For kcal etc., no meal_slot and no
            item means the user's stated whole-day total.
        value_low: Lower bound of an estimate range (with value_high).
        value_high: Upper bound of an estimate range.
        inputs: What and how much was eaten, as the user said it (text or JSON).
        method: Estimation method/version, e.g. "mext-food-table/2026-10".
        supersedes: id (obs_…) of the row this corrects; fields you omit keep
            that row's values, meal_slot="" / item="" clear them (e.g. a meal
            row that was really the whole-day total). Never re-log a corrected
            number without it.
        retract: With supersedes, withdraw that row instead of correcting it.
        user_id: Leave empty — the current speaker is used.
        source_msg_id: Leave empty — the bot supplies the message id.
    """
    return await _obs.log_observation(
        metric=metric, value=value, unit=unit, basis=basis, observed_date=observed_date,
        meal_slot=meal_slot, item=item, value_low=value_low, value_high=value_high,
        inputs=inputs, method=method, supersedes=supersedes, retract=retract,
        user_id=user_id, source_msg_id=source_msg_id,
        header_speaker=_obs_header_speaker(ctx),
    )


async def query_observations(
    metric: str = "",
    date_from: str = "",
    date_to: str = "",
    user_id: str = "",
    limit: int = 100,
    ctx: Context | None = None,
) -> str:
    """List the current speaker's logged numbers (latest value of each, corrections applied).

    Use for trends and "what did I weigh last week" questions instead of
    searching Mem0.

    Args:
        metric: weight | body_fat | kcal | protein | fat | carbs | steps, or empty for all.
        date_from: First day, YYYY-MM-DD (JST) or today/yesterday (counted from
            the day the user's message was sent). Empty = open.
        date_to: Last day (inclusive). Empty = open.
        user_id: Leave empty — the current speaker is used.
        limit: Max rows (default 100, max 500).
    """
    return await _obs.query_observations(
        metric=metric, date_from=date_from, date_to=date_to, user_id=user_id, limit=limit,
        header_speaker=_obs_header_speaker(ctx),
    )


async def daily_summary(date: str = "", user_id: str = "", ctx: Context | None = None) -> str:
    """One day's totals for the current speaker: meal kcal/nutrients summed, latest weight/steps.

    Args:
        date: YYYY-MM-DD (JST) or today/yesterday. Default: the day the user's
            message was sent.
        user_id: Leave empty — the current speaker is used.
    """
    return await _obs.daily_summary(date=date, user_id=user_id,
                                    header_speaker=_obs_header_speaker(ctx))


if _obs.tools_enabled():
    for _obs_tool in (log_observation, query_observations, daily_summary):
        mcp.tool()(_obs_tool)


if __name__ == "__main__":
    log.info("Starting mem0 MCP server (default user_id=%s)", DEFAULT_USER_ID)
    # Shared-instance mode: when MCP_HTTP_PORT is set, serve one streamable-HTTP
    # daemon that every parallel Claude Code session shares (see systemd unit
    # mcp-mem0-shared.service). When unset, fall back to stdio so the Discord
    # bot's on-demand spawn path and `claude mcp add ... -- python …` keep
    # working unchanged. MUST remain backward compatible.
    _http_port = os.environ.get("MCP_HTTP_PORT")
    if _http_port:
        mcp.settings.host = "127.0.0.1"
        mcp.settings.port = int(_http_port)
        log.info("mem0 MCP serving streamable-http on 127.0.0.1:%s/mcp", _http_port)
        mcp.run(transport="streamable-http")
    else:
        mcp.run()
