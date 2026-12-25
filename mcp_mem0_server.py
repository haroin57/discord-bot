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
from services.mem0 import add_outbox as _add_outbox  # noqa: E402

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
            lines.append(f"- {_scrub_fact_text(bounded_text)}{suffix}")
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


def _get_memory_sync(mem, memory_id: str) -> dict | None:
    try:
        return mem.get(memory_id)
    except IndexError:
        # mem0's ChromaDB.get indexes an empty result when the id is absent.
        return None


async def _memory_owner(memory_id: str) -> str | None:
    """Return the namespace owning ``memory_id``, or None when it does not exist.

    One by-id lookup instead of listing the namespace (#136): a listing is
    bounded by the SDK page size and grows with the namespace. Raises when the
    store is unavailable or the lookup fails, so the caller fails closed.
    """
    # Resolve the store the way delete_memory does, so the ownership check and
    # the delete see the same instance: services.mem0.client, or llm_mem0.client
    # behind the alpha facade.
    import services.mem0 as mem0_pkg
    store = sys.modules[mem0_pkg.delete_memory.__module__]
    mem = await asyncio.to_thread(store._get_mem0)
    if mem is None:
        raise RuntimeError("Mem0 is unavailable")
    record = await asyncio.to_thread(_get_memory_sync, mem, memory_id)
    if not isinstance(record, dict):
        return None
    metadata = record.get("metadata")
    owner = record.get("user_id") or (metadata.get("user_id") if isinstance(metadata, dict) else None)
    return str(owner) if owner else None


async def _enqueue_add(outbox_dir: str, user_id: str, msgs: list[dict[str, str]],
                       metadata: dict) -> str | None:
    """Queue one ``add`` durably; None means "fall back to the synchronous add"."""
    job = {"user_id": user_id, "messages": msgs, "metadata": metadata or None,
           "request_id": (metadata or {}).get("request_id")}
    try:
        return await asyncio.to_thread(_add_outbox.enqueue, outbox_dir, job)
    except _add_outbox.SyncRequired as exc:
        # Full queue, request_id reused with other content, or an input the
        # alpha ingest refuses without request_id: the model needs the result.
        log.warning("mem0 add stored synchronously: %s", exc)
    except Exception as exc:
        log.warning("mem0 add outbox enqueue failed (%s); storing synchronously",
                    type(exc).__name__)
    return None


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
        else:
            memories = await search_memories(query=query, user_id=user_id, limit=limit, **scope_kwargs)
    except ValueError:
        return "(rejected: invalid search parameters)"
    except Exception:
        return "(mem0 search failed: store or retrieval unavailable)"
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
    # Issue #151 A1: queue for the bot's background worker instead of awaiting
    # extraction here (MEM0_MCP_ADD_ASYNC=0 or no outbox dir -> synchronous).
    outbox_dir = _add_outbox.outbox_dir_from_env()
    if outbox_dir is not None:
        job_id = await _enqueue_add(outbox_dir, user_id, msgs, metadata)
        if job_id is not None:
            return _add_outbox.QUEUED_REPLY.format(job_id=job_id)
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
       The record is fetched by id, so the check does not depend on how many
       memories the namespace holds. A foreign id and a missing id get the
       same refusal, so the response does not reveal which ids exist.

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
        owner = await _memory_owner(memory_id)
    except Exception:
        return "(mem0 delete failed: store unavailable; ownership could not be verified)"
    if owner != user_id:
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


# ---------------------------------------------------------------------------
# Shared streamable-HTTP runtime (#149)
#
# Only the HTTP mode (``MCP_HTTP_PORT``) uses this; every knob is an env var
# and an unset env keeps the previous behaviour, so stdio spawns and plain
# ``mcp.run(transport="streamable-http")`` semantics are unchanged.
#   MCP_STATELESS_HTTP=1            no per-client session state: a client that
#                                   vanishes without DELETE leaves nothing behind
#   MEM0_DEFAULT_EXECUTOR_WORKERS=N cap asyncio.to_thread's pool (fewer threads,
#                                   fewer glibc malloc arenas)
#   MEM0_MALLOC_TRIM_INTERVAL_S=S   call glibc malloc_trim(0) every S seconds
#   MEM0_HOOK_SOCKET=/path          also serve the UserPromptSubmit hook protocol
#                                   (mem0_hook_daemon.py) from this process, so
#                                   the Mem0 stack is loaded once, not twice
# ---------------------------------------------------------------------------
import contextlib  # noqa: E402
import ctypes  # noqa: E402
from concurrent.futures import ThreadPoolExecutor  # noqa: E402

_HOOK_USER_ID = DEFAULT_USER_ID  # mem0_hook_daemon.USER_ID
_HOOK_READ_TIMEOUT_S = 10.0  # mem0_hook_daemon: a client must send its line within 10 s


def _env_flag(name: str) -> bool:
    return (os.environ.get(name) or "").strip().lower() in {"1", "true", "yes", "on"}


def _env_number(name: str, cast, default):
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return cast(raw)
    except ValueError:
        log.warning("ignoring %s=%r (not a number)", name, raw)
        return default


def _malloc_trim_function():
    """glibc ``malloc_trim`` or None (other libc / platform)."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        trim = ctypes.CDLL("libc.so.6").malloc_trim
    except (OSError, AttributeError):
        return None
    trim.argtypes = [ctypes.c_size_t]
    trim.restype = ctypes.c_int
    return trim


async def _malloc_trim_loop(interval_s: float, trim) -> None:
    while True:
        await asyncio.sleep(interval_s)
        try:
            await asyncio.to_thread(trim, 0)
        except Exception as exc:  # noqa: BLE001 - best effort, never stop the loop
            log.warning("malloc_trim failed (non-fatal): %s", type(exc).__name__)


async def _hook_handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """The mem0_hook_daemon.py protocol: one query line in, one prompt block out."""
    try:
        raw = await asyncio.wait_for(reader.readline(), timeout=_HOOK_READ_TIMEOUT_S)
        query = raw.decode("utf-8", "replace").strip()
        block = ""
        if query:
            try:
                from services.mem0.format import format_memories_for_prompt
                from services.mem0.search import search_memories_smart as _hook_search

                results = await _hook_search(
                    query, _HOOK_USER_ID, limit=4,
                    rewrite=False, rerank=False, include_core=True,
                )
                block = format_memories_for_prompt(results) or ""
            except Exception:  # noqa: BLE001 - the hook must never fail the prompt
                block = ""
        writer.write(block.encode("utf-8"))
        await writer.drain()
    except (asyncio.TimeoutError, ConnectionError):
        pass  # slow or vanished client: close without an answer
    finally:
        writer.close()


async def _start_hook_server(path: str) -> asyncio.AbstractServer:
    if os.path.exists(path):
        os.remove(path)
    server = await asyncio.start_unix_server(_hook_handle, path=path)
    os.chmod(path, 0o600)
    return server


@contextlib.asynccontextmanager
async def _shared_http_runtime():
    """Start the #149 extras inside the HTTP server's event loop; undo them on exit."""
    loop = asyncio.get_running_loop()
    workers = _env_number("MEM0_DEFAULT_EXECUTOR_WORKERS", int, 0)
    if workers > 0:
        loop.set_default_executor(ThreadPoolExecutor(max_workers=workers, thread_name_prefix="mem0-io"))
    tasks: list[asyncio.Task] = []
    interval = _env_number("MEM0_MALLOC_TRIM_INTERVAL_S", float, 0.0)
    trim = _malloc_trim_function() if interval > 0 else None
    if trim is not None:
        tasks.append(asyncio.create_task(_malloc_trim_loop(interval, trim), name="mem0-malloc-trim"))
    hook_path = (os.environ.get("MEM0_HOOK_SOCKET") or "").strip()
    hook_server = await _start_hook_server(hook_path) if hook_path else None
    log.info(
        "shared HTTP runtime: stateless=%s executor_workers=%s malloc_trim=%s hook_socket=%s",
        bool(mcp.settings.stateless_http), workers or "default",
        f"{interval:g}s" if trim is not None else "off", hook_path or "off",
    )
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if hook_server is not None:
            hook_server.close()
            await hook_server.wait_closed()
            with contextlib.suppress(OSError):
                os.remove(hook_path)


def _shared_http_app():
    """``mcp.streamable_http_app()`` with :func:`_shared_http_runtime` in its lifespan."""
    if _env_flag("MCP_STATELESS_HTTP"):
        mcp.settings.stateless_http = True
    app = mcp.streamable_http_app()
    inner = app.router.lifespan_context

    @contextlib.asynccontextmanager
    async def lifespan(starlette_app):
        async with inner(starlette_app), _shared_http_runtime():
            yield

    app.router.lifespan_context = lifespan
    return app


async def _serve_shared_http() -> None:
    """Same as FastMCP.run_streamable_http_async, with the #149 runtime."""
    import uvicorn

    config = uvicorn.Config(
        _shared_http_app(),
        host=mcp.settings.host,
        port=mcp.settings.port,
        log_level=mcp.settings.log_level.lower(),
    )
    await uvicorn.Server(config).serve()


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
        import anyio

        anyio.run(_serve_shared_http)
    else:
        mcp.run()
