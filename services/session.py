"""Session and conversation persistence — matches free-code utils/sessionStorage.ts pattern.

JSONL append-only transcripts per channel, JSON for SDK session IDs.
"""

import asyncio
import json
import logging
import os
import re
import time
import uuid
from collections import OrderedDict

from config import (
    COMPACT_HISTORY_ASSISTANT_CHARS,
    COMPACT_HISTORY_CONTEXT_SNAPSHOT_CHARS,
    COMPACT_HISTORY_TOOL_RESULT_CHARS,
    COMPACT_HISTORY_USER_CHARS,
    HISTORY_DIR,
    MAX_MESSAGES_PER_CHANNEL,
    MAX_SESSIONS,
    SESSIONS_PATH,
)
from services.session_registry import (
    ProviderName,
    SessionInfo,
    SessionRegistry,
    SessionRepository,
)
from services.stable_replay import StableReplayWindow

log = logging.getLogger(__name__)
_stable_api_replay_window = StableReplayWindow(max_channels=MAX_SESSIONS)

# ---------------------------------------------------------------------------
# SDK session IDs (channel_id -> SessionInfo for --resume)
# ---------------------------------------------------------------------------

_session_repository = SessionRepository(lambda: SESSIONS_PATH)
_session_registry = SessionRegistry(_session_repository, max_sessions=MAX_SESSIONS)

# Private aliases retained for the existing characterization suite. The state
# itself is owned by SessionRegistry; these are not independent containers.
_sessions_store = _session_registry._sessions
_save_tasks = _session_registry._save_tasks


def session_registry() -> SessionRegistry:
    return _session_registry


def initialize_session_registry(*, force: bool = False) -> SessionRegistry:
    _session_registry.load(force=force)
    return _session_registry


async def ensure_session_registry_loaded() -> SessionRegistry:
    await _session_registry.ensure_loaded()
    return _session_registry


async def flush_session_registry() -> None:
    await _session_registry.flush()


async def close_session_registry() -> None:
    await _session_registry.close()


def reset_session_registry_for_tests() -> None:
    _session_registry.reset_memory_only()


def invalidate_provider_continuity(
    provider: ProviderName,
    channel_id: int,
    user_id: int | None,
) -> None:
    _session_registry.invalidate_provider(provider, channel_id, user_id)


def validate_provider_continuity(
    provider: ProviderName,
    channel_id: int,
    user_id: int | None,
) -> None:
    _session_registry.validate_provider(provider, channel_id, user_id)


def is_provider_continuity_invalid(
    provider: ProviderName,
    channel_id: int,
    user_id: int | None,
) -> bool:
    return _session_registry.is_provider_invalid(provider, channel_id, user_id)


def get_session(channel_id: int, user_id: int | None) -> "SessionInfo | None":
    """Return the SessionInfo for (channel_id, user_id), or None if absent."""
    return _session_registry.get(channel_id, user_id)


def set_session(channel_id: int, user_id: int | None, info: "SessionInfo") -> None:
    """Store info under the composite key through the process registry."""
    _session_registry.set(channel_id, user_id, info)


def clear_session(channel_id: int, user_id: int | None) -> None:
    """Remove the session for (channel_id, user_id) if present."""
    _session_registry.clear(channel_id, user_id)


def clear_all_sessions_for_channel(channel_id: int) -> int:
    """Drop every (channel_id, *) session. Returns the number dropped."""
    return _session_registry.clear_all_for_channel(channel_id)


def clear_channel_context(channel_id: int) -> dict:
    """Clear the channel's conversation context.

    Two effects (both required for a true "fresh start"):
      1. Rename the JSONL transcript to ``{channel_id}.jsonl.cleared-<ts>``
         so replay-history load sees no prior turns. NOT deleted — kept for
         audit / rollback (mv is atomic on the same filesystem, replay uses
         only ``{channel_id}.jsonl``).
      2. Drop every in-memory session keyed on this channel_id so the next
         turn takes the cold-start path (no session_id, no resume flag).

    Returns a small report dict for the caller to surface:
      {archived_path: str|None, bytes: int, sessions_dropped: int}
    """
    _validate_channel_id(channel_id)
    # Do not archive the transcript when durable session state failed to load:
    # the matching session deletion would be rejected, leaving a split clear.
    _session_registry._ensure_mutable()
    report: dict[str, str | int | None] = {
        "archived_path": None,
        "bytes": 0,
        "sessions_dropped": 0,
    }
    src = _history_file(channel_id)
    try:
        st = os.stat(src)
        report["bytes"] = st.st_size
        ts = time.strftime("%Y%m%dT%H%M%S")
        dst = f"{src}.cleared-{ts}"
        os.rename(src, dst)
        try:
            os.chmod(dst, 0o600)
        except OSError:
            pass
        report["archived_path"] = dst
    except FileNotFoundError:
        pass  # 履歴が無いチャンネル: session drop だけやる
    report["sessions_dropped"] = clear_all_sessions_for_channel(channel_id)
    return report


def _schedule_save() -> None:
    """Compatibility wrapper for the registry's ordered writer."""
    _session_registry.request_save()


def _flatten_sessions(
    store: "OrderedDict[tuple[int, int | None], SessionInfo]",
) -> "OrderedDict[int, SessionInfo]":
    """Convert composite-key store to the channel_id-keyed format for disk.

    For each channel_id the last seen entry wins (user_id=None legacy bucket
    is included unless a user-specific entry for the same channel exists later
    in insertion order).
    """
    flat: OrderedDict[int, SessionInfo] = OrderedDict()
    for (ch, _uid), info in store.items():
        flat[ch] = info
    return flat


def shared_sessions():
    """Return the legacy channel view backed directly by SessionRegistry."""
    initialize_session_registry()
    return _session_registry.channel_view


def load_sessions() -> OrderedDict[int, SessionInfo]:
    _session_registry.load()
    return _session_registry.channel_projection()


def save_sessions(
    s: OrderedDict[int, SessionInfo], *, _path: str | None = None
) -> None:
    target = _path or SESSIONS_PATH
    if os.path.abspath(target) == os.path.abspath(SESSIONS_PATH):
        _session_registry.replace_channel_sessions(s)
        return

    # Isolated-path compatibility is used by persistence tests and utilities.
    # It still goes through the same repository/registry format and writer.
    isolated = SessionRegistry(SessionRepository(target), max_sessions=MAX_SESSIONS)
    isolated.load()
    isolated.replace_channel_sessions(s)


def update_session(
    sessions: OrderedDict[int, SessionInfo],
    channel_id: int,
    info: SessionInfo,
    user_id: int | None = None,
) -> None:
    """Mutate the session dict in-place and schedule a non-blocking save.

    The dict mutation is synchronous (cheap, single hash lookup + LRU pop)
    but the disk write is offloaded to a worker thread via `asyncio.to_thread`
    so the event loop does not stall on every Discord message that produces
    a new SDK session ID. Falls back to a synchronous save when called
    outside an event loop (tests / CLI scripts).

    `user_id` is forwarded to `set_session` so the internal composite-key
    store is also updated. Pass None for backward-compatible behavior.
    """
    # The registry is the durable owner. Admit its mutation before changing a
    # compatibility mapping so a sticky load failure cannot leak a partial
    # in-memory update to the caller.
    set_session(channel_id, user_id, info)
    if sessions is not _session_registry.channel_view:
        sessions[channel_id] = info
        sessions.move_to_end(channel_id)
        while len(sessions) > MAX_SESSIONS:
            sessions.popitem(last=False)


def _on_save_done(task: asyncio.Task) -> None:
    """Discard the task ref and surface any save error to the logger.

    Without this, an exception from save_sessions (disk full, permission
    error, etc.) would be deferred to GC as "Task exception was never
    retrieved" — silent in unattended Discord bots.
    """
    _save_tasks.discard(task)
    if task.cancelled():
        return
    try:
        exc = task.exception()
    except asyncio.CancelledError:
        return
    if exc is not None:
        log.error(
            "save_sessions failed: %s",
            exc,
            exc_info=(type(exc), exc, exc.__traceback__),
        )


# ---------------------------------------------------------------------------
# JSONL conversation history (free-code: {sessionId}.jsonl)
# ---------------------------------------------------------------------------
_CHANNEL_ID_MIN = 10**14
_CHANNEL_ID_MAX = 10**19


def _validate_channel_id(channel_id: int) -> None:
    if not isinstance(channel_id, int) or not (
        _CHANNEL_ID_MIN <= channel_id <= _CHANNEL_ID_MAX
    ):
        raise ValueError(f"invalid channel_id range: {channel_id!r}")


def _history_file(channel_id: int) -> str:
    _validate_channel_id(channel_id)
    return os.path.join(HISTORY_DIR, f"{channel_id}.jsonl")


def append_jsonl(channel_id: int, entry: dict) -> None:
    """Append a single entry to the channel's JSONL transcript (fire-and-forget safe)."""
    _validate_channel_id(channel_id)
    from services.work_context import current_conversation
    privacy = current_conversation.get()
    if privacy is not None:
        from services.memory_policy import get_memory_policy
        policy = get_memory_policy()
        if not policy.is_current(privacy.epoch):
            raise RuntimeError("Stale memory epoch cannot be persisted as current context")
        entry = dict(entry)
        entry["memory_epoch"] = privacy.epoch
        entry["audience_key"] = policy.audience_key(
            privacy.owner_id, privacy.channel_id, privacy.private,
        )
        entry["owner_id"] = privacy.owner_id
        if privacy.source_message_id is not None:
            entry["source_message_id"] = privacy.source_message_id
    entry["timestamp"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    entry["channel_id"] = channel_id
    # Open with 0o600 so conversation transcripts are not world-readable on a
    # shared host. O_APPEND keeps the append-only semantics; O_NOFOLLOW refuses
    # to follow a symlink at the history-file path.
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW
    fd = os.open(_history_file(channel_id), flags, 0o600)
    # fchmod enforces 0o600 even when the file pre-existed with looser
    # permissions (the mode argument is only applied on create).
    os.fchmod(fd, 0o600)
    # Explicit buffering avoids tiny unbuffered writes on spinning disks.
    with os.fdopen(fd, "a", encoding="utf-8", buffering=8192) as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())

    # Mirror the line into the BM25 history index for per-turn literal recall.
    # Single chokepoint: every transcript write goes through append_jsonl, so
    # hooking here covers both the OAuth (entry.py) and API-key (__init__.py)
    # paths uniformly. Non-fatal — a transcript must persist even if indexing
    # fails. Caller already runs append_jsonl off the event loop via to_thread,
    # so the synchronous index write piggybacks on that thread.
    try:
        role = entry.get("role")
        content = entry.get("content")
        if role and content:
            from services.mem0 import history_index

            identity = {}
            if getattr(history_index, "__name__", "").startswith("llm_mem0."):
                identity = {key: str(entry.get(key) or "") for key in ("author_id", "source_id")}
            history_index.index_line(
                channel_id,
                entry.get("timestamp", ""),
                role,
                content,
                author=entry.get("author", ""),
                **identity,
            )
    except Exception as exc:
        log.warning("history index update failed (non-fatal): %s", exc)

    # Phase 5: also mirror into the semantic (vector) transcript index. The
    # env flag is checked BEFORE importing so the default-OFF path adds zero
    # work here (no import, no call) — append_jsonl is on the concurrent write
    # path and any extra latency widens the BM25 write race above. Own try so a
    # vector-store hiccup never affects the BM25 path.
    try:
        from config import MEM0_HISTORY_EMBED_ENABLED

        if MEM0_HISTORY_EMBED_ENABLED:
            role = entry.get("role")
            content = entry.get("content")
            if role and content:
                from services.mem0 import history_embed

                identity = {}
                if getattr(history_embed, "__name__", "").startswith("llm_mem0."):
                    identity = {key: str(entry.get(key) or "") for key in ("author_id", "source_id")}
                history_embed.index_line(
                    channel_id,
                    entry.get("timestamp", ""),
                    role,
                    entry.get("author", ""),
                    content,
                    **identity,
                )
    except Exception as exc:
        log.warning("history embed update failed (non-fatal): %s", exc)

    # Durable Cloudflare R2 mirror.  archive_history_entry only writes to the
    # local spool here; the background worker performs network I/O later.  Keep
    # this independent from both indexes so an R2/configuration failure cannot
    # affect the canonical local JSONL.
    try:
        from services.r2_archive import archive_history_entry

        archive_history_entry(channel_id, entry)
    except Exception as exc:
        log.warning("R2 history staging failed (non-fatal): %s", exc)


_CONTEXT_BLOCK_RE = re.compile(
    r"<(?P<tag>retrieved_memories|kanae_self_memory)(?:\s[^>]*)?>.*?</(?P=tag)>",
    re.DOTALL,
)


def _compact_text(text: str, limit: int) -> str:
    text = text or ""
    if len(text) <= limit:
        return text
    return text[:limit] + "\n[...truncated by compact history cap...]"


def extract_context_snapshot(
    prompt_text: str,
    limit: int = COMPACT_HISTORY_CONTEXT_SNAPSHOT_CHARS,
) -> str:
    """Pull the Mem0 / kanae_self_memory blocks that precede untrusted user input.

    Anything inside the ``<untrusted_user_input>`` wrapper is data, not
    recall context — skip it. The blocks before the wrapper are the
    host-injected recall snapshot we want to persist alongside the turn.
    """
    trusted_prefix = (prompt_text or "").split("<untrusted_user_input>", 1)[0]
    blocks = [m.group(0).strip() for m in _CONTEXT_BLOCK_RE.finditer(trusted_prefix)]
    return _compact_text("\n\n".join(blocks), limit) if blocks else ""


def prompt_has_context_snapshot(prompt_text: str) -> bool:
    return bool(extract_context_snapshot(prompt_text, limit=1))


def _clean_author_label(author: str) -> str:
    """Sanitize a speaker label for safe inline use in ``[発言者: ...]``.

    Strips newlines and the ``]`` that would close the attribution bracket, so
    a stored label can't break the prompt fence on replay. Labels come from the
    config SPEAKER_LABELS table (operator-controlled), so this is belt-and-braces.
    """
    return author.replace("\n", " ").replace("\r", " ").replace("]", "").strip()[:40]


def _cap_tool_result_content(content, limit: int):
    """Cap a tool_result block's ``content`` (str, or list of text/image blocks)."""
    if isinstance(content, str):
        return _compact_text(content, limit)
    if isinstance(content, list):
        out = []
        for b in content:
            if (
                isinstance(b, dict)
                and b.get("type") == "text"
                and isinstance(b.get("text"), str)
            ):
                nb = dict(b)
                nb["text"] = _compact_text(b["text"], limit)
                out.append(nb)
            else:
                out.append(b)
        return out
    return content


def _strip_display_text_tool_call(content) -> str:
    """Strip text-form tool-call XML from a flattened display string."""
    if not isinstance(content, str):
        return content if isinstance(content, str) else ""
    from services.claude_api.errors import strip_text_tool_call

    return strip_text_tool_call(content).strip()


def _strip_text_tool_calls_in_blocks(content: list) -> list:
    """Strip text-form tool-call XML from text blocks; drop emptied ones.

    A text block whose body is (or ends in) a plain-text ``<invoke …>`` /
    ``<function_calls>`` span is a non-executing tool-call artifact that
    poisons resume (the model mimics its own broken format). Stripping it
    here, at both the persist and replay chokepoints, cuts the source and
    decontaminates existing transcripts
    (docs/2026-06-13_tool_call_text_invoke_poison.md).
    """
    from services.claude_api.errors import (
        contains_text_tool_call,
        strip_text_tool_call,
    )

    out = []
    for b in content:
        if (
            isinstance(b, dict)
            and b.get("type") == "text"
            and contains_text_tool_call(b.get("text") or "")
        ):
            cleaned = strip_text_tool_call(b["text"])
            if cleaned.strip():
                out.append({**b, "text": cleaned})
            # else: block was nothing but a text-form tool call → drop it
        else:
            out.append(b)
    return out


def _prepare_api_messages(
    turns: list[dict],
    tool_result_limit: int = COMPACT_HISTORY_TOOL_RESULT_CHARS,
) -> list[dict]:
    """Return a JSON-safe, tool_result-capped copy of structured turns.

    ``turns`` are the assistant + tool_result messages the agent loop appended
    to its in-memory history (already plain block-dicts via ``_block_to_dict``).
    We copy defensively so the live in-memory history is never mutated, and cap
    each tool_result payload so a huge Bash dump / file read does not bloat every
    future replay. thinking ``signature`` and tool_use ``id``/``input`` are kept
    verbatim — they are load-bearing for the resumed request. Text-form tool
    calls are stripped so they never enter the transcript (write-time poison
    guard, 2026-06-13).
    """
    prepared: list[dict] = []
    for m in turns:
        role = m.get("role")
        content = m.get("content")
        if isinstance(content, list):
            new_content = []
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    nb = dict(b)
                    nb["content"] = _cap_tool_result_content(
                        b.get("content"), tool_result_limit
                    )
                    new_content.append(nb)
                else:
                    new_content.append(b)
            new_content = _strip_text_tool_calls_in_blocks(new_content)
            if role == "assistant":
                new_content = _sanitize_assistant_fallback_blocks(new_content)
            if not new_content:
                # Whole turn was a text-form tool call artifact — drop it so
                # it is never persisted (would otherwise poison future resumes).
                continue
            prepared.append({"role": role, "content": new_content})
        else:
            prepared.append({"role": role, "content": content})
    return prepared


# Opening tag of the night-time directive prompt_builder injects. Any turn
# that contains it keeps the compact form (the tag is never stored verbatim).
_SLEEP_DIRECTIVE_TAG = "<sleep_enforcement"


def storable_sent_content(sent_user_content: object) -> str | None:
    """The sent user turn to persist verbatim, or None for the compact form.

    HISTORY_PERSIST_SENT_USER_TURN=1 switches this on (ADR-0078); the default
    0 keeps today's compact row. Only plain-text turns up to
    COMPACT_HISTORY_SENT_USER_CHARS (default 40000) qualify: image turns are a
    block list and an oversized turn would bloat every later replay. A turn
    that carried the sleep-enforcement directive keeps the compact form too:
    replayed later it would read as a standing instruction in an old turn
    (the caller excludes the post-compaction recovery directive the same way).
    """
    if os.environ.get("HISTORY_PERSIST_SENT_USER_TURN", "0") != "1":
        return None
    if not isinstance(sent_user_content, str) or not sent_user_content:
        return None
    if _SLEEP_DIRECTIVE_TAG in sent_user_content:
        return None
    try:
        cap = int(os.environ.get("COMPACT_HISTORY_SENT_USER_CHARS", "40000"))
    except ValueError:
        cap = 40000
    if len(sent_user_content) > cap:
        return None
    return sent_user_content


def build_compact_history_entries(
    raw_user_text: str,
    prompt_text: str,
    assistant_text: str,
    *,
    previous_context_snapshot: str = "",
    author: str = "",
    author_id: str = "",
    source_id: str = "",
    api_messages: list[dict] | None = None,
    channel_delta: dict | None = None,
    sent_user_content: object = None,
    effort_marker: dict | None = None,
) -> tuple[dict, dict]:
    """Build the user+assistant JSONL pair without re-saving the full prompt.

    The historic JSONL stored ``prompt_text`` verbatim, which meant every
    replay re-sent Mem0, kanae_state, kanae_self_memory, the trusted
    header, and the untrusted wrapper. Compact storage drops all of that
    and keeps only the raw user message and assistant reply, plus a
    ``context_snapshot`` field that carries the latest Mem0 blocks for
    short follow-ups. The snapshot is replayed by ``load_api_replay_channel``
    only; the web history view ignores it.

    ``author`` (stable speaker label) is stamped onto the user entry so a
    later resume can attribute past turns when multiple admins share a channel.
    Empty string = no attribution recorded (back-compat: old rows have no author).

    ``api_messages`` (optional) is the agent loop's full structured expansion
    for THIS request — the assistant thinking(+signature)/tool_use turns and
    their tool_result turns. When supplied it is attached to the assistant entry
    so ``load_api_replay_channel`` can replay a lossless, CLI-shaped transcript
    instead of the flattened ``content`` text (the structureless replay was the
    cause of the resume refusals). The ``content`` field stays a display string
    either way, so the web view / BM25 index are unaffected, and old rows lacking
    this field replay via ``content`` (back-compat). Because each request's whole
    tool_use/tool_result expansion lives inside one assistant row, tail
    truncation can never split a tool_use from its tool_result.

    ``channel_delta`` (optional, ADR-0070) is the turn's channel-continuity
    record (``TurnDeltaRecord.row_fields()``): the Discord id of the message
    being answered and, on admin turns, the channel-scoped watermark
    ``seen_until_message_id``. Absent on old rows and non-Discord callers.

    ``sent_user_content`` (optional, ADR-0078) is the user turn exactly as it
    went to the API. With ``HISTORY_PERSIST_SENT_USER_TURN=1`` a text-only turn
    within ``COMPACT_HISTORY_SENT_USER_CHARS`` is stored as ``sent_content``
    and replayed verbatim; anything else keeps the compact form.

    ``effort_marker`` (optional, ADR-0079) is the ``output_config`` of the
    per-message effort marker this turn's request carried after the user
    turn. Pass it only when the marker was sent; replay puts it back verbatim.
    """
    snapshot = extract_context_snapshot(prompt_text) or previous_context_snapshot
    user_entry: dict = {
        "role": "user",
        "content": _compact_text(raw_user_text or "", COMPACT_HISTORY_USER_CHARS),
    }
    cleaned_author = _clean_author_label(author) if author else ""
    if cleaned_author:
        user_entry["author"] = cleaned_author
    if author_id:
        user_entry["author_id"] = str(author_id)
    # IDs identify local transcript evidence, not fabricated Discord message
    # URLs. A shared turn prefix also lets replay pair concurrent speakers.
    source_id = source_id or f"transcript:{uuid.uuid4().hex}"
    user_entry["source_id"] = f"{source_id}:user"
    if snapshot:
        user_entry["context_snapshot"] = _compact_text(
            snapshot, COMPACT_HISTORY_CONTEXT_SNAPSHOT_CHARS
        )
    if channel_delta:
        for key in ("discord_message_id", "seen_until_message_id"):
            value = channel_delta.get(key)
            if value:
                user_entry[key] = str(value)
        # What the turn showed of the channel (sanitized lines + trust split);
        # load_api_replay_channel prepends it to this user turn on replay.
        if isinstance(channel_delta.get("channel_delta"), dict):
            user_entry["channel_delta"] = channel_delta["channel_delta"]
    sent = storable_sent_content(sent_user_content)
    if sent is not None:
        user_entry["sent_content"] = sent
    if isinstance(effort_marker, dict) and effort_marker:
        user_entry["effort_marker"] = dict(effort_marker)
    # Strip any text-form tool-call XML from the display string too, so the
    # web view / BM25 index / flattened-replay fallback never carry poison.
    # If the reply was nothing but a text-form call, the display string ends
    # up empty — fine, the (cleaned) api_messages is the load-bearing replay.
    from services.claude_api.errors import contains_text_tool_call

    assistant_display = assistant_text or ""
    if contains_text_tool_call(assistant_display):
        assistant_display = _strip_display_text_tool_call(assistant_display)
    assistant_entry: dict = {
        "role": "assistant",
        "content": _compact_text(assistant_display, COMPACT_HISTORY_ASSISTANT_CHARS),
        "source_id": f"{source_id}:assistant",
    }
    if api_messages:
        prepared = _prepare_api_messages(api_messages)
        if prepared:
            assistant_entry["api_messages"] = prepared
    return user_entry, assistant_entry


def _tail_jsonl(
    path: str,
    max_entries: int,
    *,
    include_context_snapshot: bool = False,
    max_age_days: int | None = None,
    include_timestamp: bool = False,
    stats: dict | None = None,
) -> list[dict]:
    """Read the last `max_entries` valid role='user'/'assistant' rows from a JSONL file.

    When ``max_age_days`` is set, entries whose ``timestamp`` is older than
    that many days are silently dropped (counted in ``stats["aged_out"]``
    when a ``stats`` dict is passed, so callers can tell a row fell out).

    Reads from the end of the file in chunks to avoid loading huge transcripts
    into memory on hot-path access. Accumulates chunks in a list and joins
    once at the end so the buffer concatenation is O(n) instead of the
    previous `data = read() + data` pattern which was O(n²) in memory churn
    (1 MB file → ~64 MB intermediate allocation under the old pattern).
    """
    if max_entries <= 0 or not os.path.isfile(path):
        return []
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            chunk = 8192
            # `append` + single `reverse()` is strictly O(n) total. The
            # `insert(0, ...)` alternative is O(N) per call → O(N²) overall
            # (negligible at typical sizes but the cleaner idiom).
            chunks: list[bytes] = []
            lines_found = 0
            pos = size
            # Read chunks from the tail until we have enough newlines or hit BOF.
            while pos > 0 and lines_found <= max_entries * 2:
                read_size = min(chunk, pos)
                pos -= read_size
                f.seek(pos)
                buf = f.read(read_size)
                chunks.append(buf)
                # Count newlines in the new chunk only — total grows monotonically.
                lines_found += buf.count(b"\n")
            chunks.reverse()
            text = b"".join(chunks).decode("utf-8", errors="replace")
            # If we stopped before BOF, the first decoded "line" is almost
            # always a partial record left over from where the chunk boundary
            # bisected an entry. Trying to json.loads() that half-record was
            # the source of the steady stream of "Skipping corrupted JSONL
            # line: Expecting value" warnings on every load. Drop it.
            reached_bof = pos == 0
    except OSError:
        return []

    lines = text.splitlines()
    if lines and not reached_bof:
        lines = lines[1:]

    cutoff_dt = None
    if max_age_days is not None:
        from datetime import datetime, timezone, timedelta

        cutoff_dt = datetime.now(timezone.utc) - timedelta(days=max_age_days)

    messages: list[dict] = []
    # Parse newest rows first. Structured tool transcripts can dwarf the
    # display text; parsing rows we would immediately discard doubles that
    # CPU/allocation cost on every replay. Restore chronological order below.
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError as e:
            log.warning("Skipping corrupted JSONL line in %s: %s", path, e)
            continue
        if entry.get("role") in ("user", "assistant"):
            if cutoff_dt is not None:
                ts_str = entry.get("timestamp", "")
                if ts_str:
                    try:
                        from datetime import datetime as _dt, timezone as _tz

                        ts = _dt.fromisoformat(ts_str)
                        if ts.tzinfo is None:
                            ts = ts.replace(tzinfo=_tz.utc)
                        if ts < cutoff_dt:
                            if stats is not None and not entry.get("is_compact_summary"):
                                stats["aged_out"] = stats.get("aged_out", 0) + 1
                            continue
                    except (ValueError, TypeError):
                        pass
            msg = {"role": entry["role"], "content": entry["content"]}
            from services.work_context import current_conversation
            provenance_keys = ("memory_epoch", "audience_key", "owner_id", "source_message_id", "message_id")
            if current_conversation.get() is not None:
                provenance_keys += ("timestamp", "channel_id")
            for key in provenance_keys:
                if key in entry:
                    msg[key] = entry[key]
            # Carry the speaker label forward when present so callers that care
            # about attribution (load_api_replay_channel) can use it. Absent on
            # old rows / assistant turns — harmless to omit.
            if isinstance(entry.get("author"), str) and entry["author"]:
                msg["author"] = entry["author"]
            # Carry the lossless structured replay transcript (CLI-parity) so
            # load_api_replay_channel can expand it. Absent on old/display-only
            # rows — those replay via the flattened `content` string.
            if isinstance(entry.get("api_messages"), list):
                msg["api_messages"] = entry["api_messages"]
            # Carry the compact-summary marker (ADR-0010 phase 3) so
            # _apply_compact_summary can collapse the replay window at it.
            if entry.get("is_compact_summary") is True:
                msg["is_compact_summary"] = True
                if isinstance(entry.get("keep_tail_rows"), int):
                    msg["keep_tail_rows"] = entry["keep_tail_rows"]
            if include_timestamp and entry.get("timestamp"):
                msg["timestamp"] = entry["timestamp"]
            # ADR-0070: the channel context this turn showed (replay and
            # compaction both read it). Absent on old rows.
            if entry["role"] == "user" and isinstance(entry.get("channel_delta"), dict):
                msg["channel_delta"] = entry["channel_delta"]
            # ADR-0078: the user turn as it was sent (API replay only — it
            # holds the whole prompt, so display callers never see it).
            if (
                include_context_snapshot
                and entry["role"] == "user"
                and isinstance(entry.get("sent_content"), str)
            ):
                msg["sent_content"] = entry["sent_content"]
                # Whose turn it was: only that user replays it as sent.
                if isinstance(entry.get("author_id"), str) and entry["author_id"]:
                    msg["author_id"] = entry["author_id"]
            # ADR-0079: the effort marker the turn was sent with (API replay
            # only).
            if (
                include_context_snapshot
                and entry["role"] == "user"
                and isinstance(entry.get("effort_marker"), dict)
            ):
                msg["effort_marker"] = entry["effort_marker"]
            if include_context_snapshot and isinstance(
                entry.get("context_snapshot"), str
            ):
                msg["context_snapshot"] = entry["context_snapshot"]
                if entry.get("timestamp"):
                    msg["timestamp"] = entry["timestamp"]
            messages.append(msg)
            if len(messages) == max_entries:
                break
    messages.reverse()
    from services.conversation_policy import filter_rows
    return filter_rows(messages)


def load_history_channel(channel_id: int) -> list[dict]:
    """Load recent conversation messages for a channel (tail only)."""
    from config import HISTORY_MAX_AGE_DAYS

    _validate_channel_id(channel_id)
    return _tail_jsonl(
        _history_file(channel_id),
        MAX_MESSAGES_PER_CHANNEL * 2,
        max_age_days=HISTORY_MAX_AGE_DAYS,
    )


# ---------------------------------------------------------------------------
# Channel-continuity tail scan (ADR-0070)
# ---------------------------------------------------------------------------
_DISCORD_EPOCH_MS = 1420070400000
# Rows appended up to this long before the anchor are still scanned: a channel
# row's append time tracks its Discord receive time, but appends race by a few
# seconds and the watermark is the *request* message (its turn finishes later).
_SCAN_SLACK_MS = 120_000
# Bound the scan when no watermark exists yet (transcripts written before
# ADR-0070): stop looking for an older watermark after this many turn rows.
_SCAN_MAX_TURN_ROWS_WITHOUT_WATERMARK = 50
_SCAN_MAX_BYTES = 16 * 1024 * 1024


def snowflake_ms(message_id: int) -> int:
    """Epoch milliseconds encoded in a Discord snowflake."""
    return (int(message_id) >> 22) + _DISCORD_EPOCH_MS


def ms_to_snowflake(epoch_ms: int) -> int:
    """Smallest snowflake at ``epoch_ms`` (inclusive lower bound)."""
    return max(0, int(epoch_ms) - _DISCORD_EPOCH_MS) << 22


def _timestamp_ms(value) -> int | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        from datetime import datetime, timezone

        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except (ValueError, TypeError):
        return None


def _discord_id(value) -> int | None:
    """Parse ``123`` / ``"123"`` / ``"discord:123"`` into a snowflake."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value:
        text = value.split(":", 1)[1] if value.startswith("discord:") else value
        if text.isdigit():
            return int(text)
    return None


def _iter_lines_reverse(path: str, max_bytes: int):
    """Yield non-empty raw lines from the end of ``path`` (newest first)."""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        pos = f.tell()
        remaining = max_bytes
        buf = b""
        while pos > 0 and remaining > 0:
            size = min(65536, pos, remaining)
            pos -= size
            remaining -= size
            f.seek(pos)
            buf = f.read(size) + buf
            lines = buf.split(b"\n")
            buf = lines[0]
            for line in reversed(lines[1:]):
                if line.strip():
                    yield line
        if pos == 0 and buf.strip():
            yield buf


class ChannelTail:
    """What the newest part of a channel transcript says about continuity.

    ``anchor_id`` is the snowflake the delta starts after: the channel-scoped
    watermark (``seen_until_message_id`` of the newest admin turn) or, for
    transcripts predating ADR-0070, the newest turn's timestamp as a
    snowflake. ``channel_rows`` are the ``role: channel`` rows appended since
    the anchor (file order — not necessarily id order).
    """

    __slots__ = (
        "has_turn", "last_turn_ts", "watermark_id", "anchor_id",
        "channel_rows", "answered_ids", "known_ids", "complete",
    )

    def __init__(self) -> None:
        self.has_turn = False
        self.last_turn_ts = ""
        self.watermark_id: int | None = None
        self.anchor_id: int | None = None
        self.channel_rows: list[dict] = []
        self.answered_ids: set[int] = set()
        self.known_ids: set[int] = set()
        self.complete = False


def scan_channel_tail(
    channel_id: int,
    *,
    max_bytes: int = _SCAN_MAX_BYTES,
) -> ChannelTail:
    """Scan the channel JSONL backwards for the delta anchor and newer rows.

    Stops once rows were appended before ``anchor - _SCAN_SLACK_MS``: anything
    older cannot carry a message newer than the anchor. Scanning by append time
    (not by stopping at the anchor row) keeps channel rows that were appended
    while the anchoring turn was still running, i.e. *before* its user row.
    """
    _validate_channel_id(channel_id)
    tail = ChannelTail()
    path = _history_file(channel_id)
    if not os.path.isfile(path):
        tail.complete = True
        return tail
    stop_ms: int | None = None
    fallback_anchor_ms: int | None = None
    turn_rows_seen = 0
    for raw in _iter_lines_reverse(path, max_bytes):
        try:
            entry = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        if not isinstance(entry, dict):
            continue
        row_ms = _timestamp_ms(entry.get("timestamp"))
        if stop_ms is not None and row_ms is not None and row_ms < stop_ms:
            tail.complete = True
            break
        role = entry.get("role")
        if role == "channel":
            message_id = _discord_id(entry.get("source_id"))
            if message_id is not None:
                tail.known_ids.add(message_id)
            tail.channel_rows.append(entry)
            continue
        if role not in ("user", "assistant") or entry.get("is_compact_summary"):
            continue
        if not tail.has_turn:
            tail.has_turn = True
            tail.last_turn_ts = str(entry.get("timestamp") or "")
        turn_rows_seen += 1
        answered = _discord_id(entry.get("discord_message_id"))
        if answered is not None:
            tail.answered_ids.add(answered)
            tail.known_ids.add(answered)
        if fallback_anchor_ms is None and row_ms is not None:
            fallback_anchor_ms = row_ms
        watermark = (
            _discord_id(entry.get("seen_until_message_id"))
            if role == "user"
            else None
        )
        if watermark is not None and tail.watermark_id is None:
            tail.watermark_id = watermark
            tail.anchor_id = watermark
            tail.known_ids.add(watermark)
            stop_ms = snowflake_ms(watermark) - _SCAN_SLACK_MS
            continue
        if (
            tail.watermark_id is None
            and stop_ms is None
            and turn_rows_seen >= _SCAN_MAX_TURN_ROWS_WITHOUT_WATERMARK
        ):
            break
    else:
        tail.complete = True
    if tail.anchor_id is None and fallback_anchor_ms is not None:
        tail.anchor_id = ms_to_snowflake(fallback_anchor_ms)
    if tail.anchor_id is not None and tail.watermark_id is None:
        # Legacy transcript: keep only rows appended after the newest turn.
        cutoff = snowflake_ms(tail.anchor_id) - _SCAN_SLACK_MS
        tail.channel_rows = [
            row for row in tail.channel_rows
            if (_timestamp_ms(row.get("timestamp")) or cutoff) >= cutoff
        ]
    tail.channel_rows.reverse()
    return tail


_THINKING_BLOCK_TYPES = frozenset(("thinking", "redacted_thinking"))


def _sanitize_assistant_fallback_blocks(content: list) -> list:
    """Apply fallback replay rules when the boundary marker is available."""
    fallback_at = -1
    for index, block in enumerate(content):
        if isinstance(block, dict) and block.get("type") == "fallback":
            fallback_at = index
    if fallback_at >= 0:
        paired_server_ids = {
            block.get("tool_use_id")
            for block in content
            if isinstance(block, dict) and block.get("tool_use_id")
        }
        out = []
        for index, block in enumerate(content):
            btype = block.get("type") if isinstance(block, dict) else None
            if index < fallback_at:
                if btype in (
                    "thinking",
                    "redacted_thinking",
                    "connector_text",
                    "tool_use",
                ):
                    continue
                if (
                    btype == "server_tool_use"
                    and block.get("id") not in paired_server_ids
                ):
                    continue
            if btype == "fallback":
                block = {
                    "type": "fallback",
                    "from": {"model": (block.get("from") or {}).get("model", "")},
                    "to": {"model": (block.get("to") or {}).get("model", "")},
                }
            out.append(block)
        return out

    return content


def _has_markerless_fallback_poison(api_messages: list) -> bool:
    """Detect the known persisted shape whose fallback boundary was lost."""
    for message in api_messages:
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        content = message.get("content")
        if not isinstance(content, list) or len(content) < 2:
            continue
        if any(
            isinstance(block, dict) and block.get("type") == "fallback"
            for block in content
        ):
            continue
        if all(
            isinstance(block, dict) and block.get("type") in _THINKING_BLOCK_TYPES
            for block in content[:2]
        ):
            return True
    return False


def _sanitize_replay_messages(api_messages: list) -> list[dict]:
    """Mirror the official CLI's transcript restoration (binary fn DKf + Wt6).

    For every assistant/user message whose content is a block list:
      - drop ``text`` blocks whose ``text`` is not a string (interrupted-stream
        artifacts — the CLI logs "dropped non-string text block(s)");
      - if that leaves the content empty, drop the whole message
        (``Array.isArray(J) && J.length===0 -> return []``);
      - otherwise keep the (possibly trimmed) message.
    Messages whose content is not a list are passed through untouched
    (DKf returns null → original kept).
    """
    out: list[dict] = []
    for m in api_messages:
        if not isinstance(m, dict):
            continue
        content = m.get("content")
        if not isinstance(content, list):
            out.append(m)
            continue
        filtered = [
            b
            for b in content
            if not (
                isinstance(b, dict)
                and b.get("type") == "text"
                and not isinstance(b.get("text"), str)
            )
        ]
        # Also strip text-form tool-call XML poison (2026-06-13) from the
        # surviving text blocks, decontaminating existing transcripts on replay.
        filtered = _strip_text_tool_calls_in_blocks(filtered)
        if m.get("role") == "assistant":
            filtered = _sanitize_assistant_fallback_blocks(filtered)
        if not filtered:
            # Sanitized down to nothing → interrupted / poison frame, drop it.
            continue
        # CLI parity (binary fn WS$, audit #15): an assistant frame whose
        # surviving blocks are ALL thinking/redacted_thinking carries no
        # replayable content — replaying it standalone induces 400s /
        # regression loops on Fable. Drop the whole frame.
        if m.get("role") == "assistant" and all(
            isinstance(b, dict) and b.get("type") in _THINKING_BLOCK_TYPES
            for b in filtered
        ):
            continue
        if filtered == content:
            out.append(m)  # unchanged
        else:
            out.append({**m, "content": filtered})
    return out


def _prune_orphan_tool_blocks(messages: list[dict]) -> list[dict]:
    """Final pairing sweep over the assembled replay window (binary fn Yy8).

    The Messages API hard-400s when a tool_use has no tool_result in the next
    user message (and vice versa). Our per-row sanitization can break pairing —
    e.g. a tool_result-only frame stripped to nothing is dropped, orphaning the
    tool_use on the assistant frame before it. This sweep runs LAST, on the
    final message list, and drops:

      1. assistant tool_use blocks whose id has no tool_result anywhere, and
      2. user tool_result blocks whose tool_use_id has no surviving tool_use.

    A message emptied by either pass is dropped whole. Pure function — the
    JSONL on disk is untouched (audit #2; the last remaining hard-400 resume
    path).
    """
    result_ids: set[str] = set()
    for m in messages:
        if m.get("role") == "user" and isinstance(m.get("content"), list):
            for b in m["content"]:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    result_ids.add(b.get("tool_use_id", ""))

    surviving_use_ids: set[str] = set()
    pass1: list[dict] = []
    for m in messages:
        content = m.get("content")
        if m.get("role") != "assistant" or not isinstance(content, list):
            pass1.append(m)
            continue
        kept = []
        for b in content:
            if (
                isinstance(b, dict)
                and b.get("type") == "tool_use"
                and b.get("id", "") not in result_ids
            ):
                log.warning(
                    "replay sweep: dropped orphan tool_use id=%s name=%s",
                    b.get("id", ""),
                    b.get("name", ""),
                )
                continue
            kept.append(b)
        if not kept:
            continue
        for b in kept:
            if isinstance(b, dict) and b.get("type") == "tool_use":
                surviving_use_ids.add(b.get("id", ""))
        pass1.append(m if kept == content else {**m, "content": kept})

    out: list[dict] = []
    for m in pass1:
        content = m.get("content")
        if m.get("role") != "user" or not isinstance(content, list):
            out.append(m)
            continue
        kept = []
        for b in content:
            if (
                isinstance(b, dict)
                and b.get("type") == "tool_result"
                and b.get("tool_use_id", "") not in surviving_use_ids
            ):
                log.warning(
                    "replay sweep: dropped orphan tool_result tool_use_id=%s",
                    b.get("tool_use_id", ""),
                )
                continue
            kept.append(b)
        if not kept:
            continue
        out.append(m if kept == content else {**m, "content": kept})
    return out


def _apply_compact_summary(rows: list[dict]) -> list[dict]:
    """Collapse the replay window at the latest compact-summary row (ADR-0010).

    A compact-summary row (``is_compact_summary``) is a plain user row whose
    content is the official-CLI style continuation summary of everything
    before it. ``keep_tail_rows`` says how many rows immediately before it
    are preserved verbatim (the "Recent messages are preserved verbatim" leg
    of the CLI compact). Rows older than that boundary are dropped from the
    replay view only — they stay in the JSONL for audit / Read access.
    """
    last = None
    for i, row in enumerate(rows):
        if row.get("is_compact_summary"):
            last = i
    if last is None:
        return rows
    srow = rows[last]
    keep = srow.get("keep_tail_rows")
    keep = keep if isinstance(keep, int) and keep > 0 else 0
    keep_start = max(0, last - keep)
    return [srow] + rows[keep_start:last] + rows[last + 1 :]


def history_file_path(channel_id: int) -> str:
    """Public path of the channel's JSONL transcript.

    Used by compaction to point the continuation summary at the full
    transcript ("read the full transcript at: …"), which かなえ can open
    with the Read tool when pre-compaction details are needed.
    """
    _validate_channel_id(channel_id)
    return _history_file(channel_id)


def load_compaction_rows(
    channel_id: int,
    *,
    include_aged: bool = False,
) -> list[dict]:
    """Row-level replay window (compact-summary applied) for compaction.

    ``include_aged`` (window-coverage compaction, ADR-0070) also returns rows
    already past ``HISTORY_MAX_AGE_DAYS`` — they must be summarized, not
    dropped — and stamps each row's ``timestamp`` for the age floor.
    """
    from config import HISTORY_MAX_AGE_DAYS

    _validate_channel_id(channel_id)
    rows = _tail_jsonl(
        _history_file(channel_id),
        MAX_MESSAGES_PER_CHANNEL * 2,
        max_age_days=None if include_aged else HISTORY_MAX_AGE_DAYS,
        include_timestamp=include_aged,
    )
    return _apply_compact_summary(rows)


class WindowCoverage:
    """Whether replay-window rows are about to fall out un-summarized.

    Rows from ``uncovered_start`` onwards (the verbatim tail kept by the
    latest summary plus everything after it) are covered by nothing but the
    window itself. ``slack_rows`` is how many more rows can be appended
    before the oldest of them leaves the ``window_rows`` tail.
    """

    __slots__ = (
        "window_rows", "rows", "summary_index", "uncovered_start",
        "oldest_needed_ms", "aged_out",
    )

    def __init__(self, rows: list[dict], *, window_rows: int, aged_out: int) -> None:
        self.window_rows = window_rows
        self.rows = len(rows)
        self.summary_index: int | None = None
        for index, row in enumerate(rows):
            if row.get("is_compact_summary"):
                self.summary_index = index
        keep = 0
        if self.summary_index is not None:
            raw_keep = rows[self.summary_index].get("keep_tail_rows")
            keep = raw_keep if isinstance(raw_keep, int) and raw_keep > 0 else 0
            self.uncovered_start = max(0, self.summary_index - keep)
        else:
            self.uncovered_start = 0
        needed = []
        if self.uncovered_start < len(rows):
            needed.append(rows[self.uncovered_start])
        if self.summary_index is not None:
            needed.append(rows[self.summary_index])
        stamps = [_timestamp_ms(row.get("timestamp")) for row in needed]
        known = [stamp for stamp in stamps if stamp is not None]
        self.oldest_needed_ms = min(known) if known else None
        self.aged_out = aged_out

    @property
    def uncovered_rows(self) -> int:
        summary = 1 if self.summary_index is not None else 0
        return max(0, self.rows - self.uncovered_start - summary)

    @property
    def slack_rows(self) -> int:
        return self.window_rows - (self.rows - self.uncovered_start)

    def compaction_plan(self, *, now_ms: int | None = None) -> dict | None:
        """Kwargs for ``compact_channel_history`` when rows are about to drop."""
        from config import (
            HISTORY_MAX_AGE_DAYS,
            HISTORY_WINDOW_COMPACT_MARGIN_DAYS,
            HISTORY_WINDOW_COMPACT_MARGIN_ROWS,
        )

        now = now_ms if now_ms is not None else int(time.time() * 1000)
        reasons: list[str] = []
        plan: dict = {}
        if self.aged_out > 0 and self.summary_index is None:
            reasons.append("aged_out")
            plan["include_aged"] = True
        if self.uncovered_rows > 0:
            if self.slack_rows < HISTORY_WINDOW_COMPACT_MARGIN_ROWS:
                reasons.append("rows")
            horizon_days = max(0, HISTORY_MAX_AGE_DAYS - HISTORY_WINDOW_COMPACT_MARGIN_DAYS)
            threshold = now - horizon_days * 86_400_000
            if self.oldest_needed_ms is not None and self.oldest_needed_ms < threshold:
                reasons.append("age")
                plan["include_aged"] = True
                plan["cover_before_ms"] = threshold
        if not reasons:
            return None
        plan["reason"] = "+".join(reasons)
        return plan


class ReplayLoad(tuple):
    """``(messages, snapshot, snapshot_ts)`` plus the window ``coverage``.

    Still a 3-tuple for every existing caller; entry.py reads ``coverage``
    to fold rows into a summary before they leave the replay window.
    ``reanchored`` (ADR-0078) is True when the stable replay window moved its
    first row on this load (first sight included): the cached message prefix
    is rebuilt anyway. False when the window kept its anchor or is not in use.
    ``sent_user_texts`` (ADR-0078) are the stored sent turns replayed verbatim.
    """

    coverage: "WindowCoverage | None"
    reanchored: bool
    sent_user_texts: tuple[str, ...]

    def __new__(
        cls, messages, snapshot, snapshot_ts, coverage=None, reanchored=False,
        sent_user_texts=(),
    ):
        instance = super().__new__(cls, (messages, snapshot, snapshot_ts))
        instance.coverage = coverage
        instance.reanchored = reanchored
        instance.sent_user_texts = tuple(sent_user_texts)
        return instance


def replay_sent_user_turns() -> bool:
    """Read-side switch for stored sent turns (ADR-0078).

    HISTORY_REPLAY_SENT_USER_TURN=0 replays every row in its compact form even
    when it stored ``sent_content`` (one cache rebuild), so a bad stored turn
    can be taken out of replay without touching the JSONL. Default 1.
    """
    return os.environ.get("HISTORY_REPLAY_SENT_USER_TURN", "1") != "0"


def snapshot_in_replayed_sent_turn(
    snapshot: str, history: list[dict], sent_user_texts: tuple[str, ...],
) -> bool:
    """True when a replayed sent turn still in ``history`` carries ``snapshot``.

    entry.py re-injects the latest Mem0 snapshot into a follow-up turn whose
    prompt has none. A stored sent turn (ADR-0078) already holds the recall
    block it went out with, so re-injecting would send it twice. The stored
    snapshot is truncated at COMPACT_HISTORY_CONTEXT_SNAPSHOT_CHARS, so a turn
    matches when it contains the snapshot or yields it on extraction.
    """
    if not snapshot or not isinstance(sent_user_texts, tuple) or not sent_user_texts:
        return False
    carrying = {
        text for text in sent_user_texts
        if snapshot in text or extract_context_snapshot(text) == snapshot
    }
    if not carrying:
        return False
    return any(
        message.get("role") == "user" and message.get("content") in carrying
        for message in history
        if isinstance(message.get("content"), str)
    )


def _stable_anchor(channel_id: int) -> str | None:
    """First-row fingerprint the stable replay window holds for the channel."""
    entry = _stable_api_replay_window._anchors.get(channel_id)
    return entry[0] if entry else None


def load_api_replay_channel(
    channel_id: int, caller_id: "int | str | None" = None,
) -> "ReplayLoad":
    """Variant of load_history_channel for the API path.

    Returns ``(messages, latest_snapshot, snapshot_timestamp)`` where
    ``messages`` is the same role/content list as
    ``load_history_channel``, ``latest_snapshot`` is the most recent
    ``context_snapshot`` recorded across the tail (or "" if none), and
    ``snapshot_timestamp`` is the ISO-8601 timestamp of the JSONL row
    that carried that snapshot (or "" if unknown). The caller
    (``entry.py``) uses the timestamp to drop stale snapshots.

    ``caller_id`` is the user the turn is for. A stored sent turn
    (ADR-0078) replays verbatim only on that user's own rows: it holds the
    recall and trusted context of its author. Other rows, rows without an
    author id and calls without a caller use the compact form.
    """
    from config import HISTORY_MAX_AGE_DAYS

    _validate_channel_id(channel_id)
    caller = str(caller_id) if caller_id is not None else ""
    extra_rows = max(0, min(MAX_MESSAGES_PER_CHANNEL, int(os.environ.get("CLAUDE_API_REPLAY_EXTRA_ROWS", "0"))))
    minimum_rows = MAX_MESSAGES_PER_CHANNEL * 2
    tail_stats: dict = {}
    rows = _tail_jsonl(
        _history_file(channel_id),
        minimum_rows + extra_rows + (1 if extra_rows else 0),
        include_context_snapshot=True,
        max_age_days=HISTORY_MAX_AGE_DAYS,
        include_timestamp=True,
        stats=tail_stats,
    )
    coverage = WindowCoverage(
        rows, window_rows=minimum_rows, aged_out=tail_stats.get("aged_out", 0),
    )
    reanchored = False
    if extra_rows:
        # Re-anchor detection without touching stable_replay: compare the
        # window's anchor fingerprint for this channel around select().
        anchor_before = _stable_anchor(channel_id)
        rows = _stable_api_replay_window.select(
            channel_id, rows, minimum_rows=minimum_rows, extra_rows=extra_rows,
        )
        anchor_after = _stable_anchor(channel_id)
        reanchored = anchor_after is not None and anchor_after != anchor_before
    # Self-heal channels already poisoned by persisted sentinel/error replies:
    # drop assistant rows whose content is "(no response)" or an error message.
    # Replaying them primes the model to keep refusing (ADR-0008). New writes are
    # already filtered in entry.py; this cleans pre-existing history at read time
    # without mutating the JSONL on disk. Lazy import avoids a layering cycle.
    from services.claude_api.errors import is_non_persistable_reply

    latest_snapshot = ""
    latest_snapshot_ts = ""
    # Track the most recent Mem0 snapshot across the FULL tail (a snapshot can
    # sit on any row) before trimming the head for replay validity.
    for row in rows:
        if row.get("context_snapshot"):
            latest_snapshot = row["context_snapshot"]
            latest_snapshot_ts = row.get("timestamp", "")

    # Collapse the window at the latest compact-summary row (ADR-0010): the
    # summary replays as a normal user turn carrying the continuation
    # preamble; rows it covers are dropped from the view.
    rows = _apply_compact_summary(rows)

    # The replayed window MUST begin with a clean user turn. The Messages API
    # rejects a leading role=assistant message, and an assistant row's
    # api_messages expansion starts with an assistant message (its tool_result
    # turns are user messages INSIDE the expansion, which would be orphaned if
    # they led the window). Tail truncation can land mid-conversation on an
    # assistant row, so drop leading assistant rows until the first row is a
    # top-level user turn (always a plain string in our format).
    start = 0
    while start < len(rows) and rows[start].get("role") != "user":
        start += 1
    rows = rows[start:]

    from services.effort_markers import stored_effort_marker

    messages: list[dict] = []
    replay_sent = replay_sent_user_turns()
    sent_texts: list[str] = []
    for row in rows:
        if row["role"] == "assistant":
            # Self-heal: never replay a persisted sentinel/error reply — it
            # primes the model to keep refusing (ADR-0008). Skipping the row
            # drops its api_messages too, so no tool_result is orphaned.
            row_content = row.get("content")
            if isinstance(row_content, str) and is_non_persistable_reply(row_content):
                continue
            api_messages = row.get("api_messages")
            if isinstance(api_messages, list) and api_messages:
                if _has_markerless_fallback_poison(api_messages):
                    # The removed boundary makes the entire structured row
                    # ambiguous, including tool_use/tool_result pairing. Fall
                    # back atomically to its display text instead of retaining
                    # a partial expansion. The append-only JSONL stays intact.
                    disp = _strip_display_text_tool_call(row.get("content"))
                    if disp:
                        messages.append({"role": "assistant", "content": disp})
                    continue
                # Lossless CLI-shaped replay: splice this request's full
                # assistant thinking(+signature)/tool_use + tool_result
                # expansion in verbatim. The whole tool_use/tool_result chain is
                # self-contained in this one row, so pairs are never split.
                # Sanitize exactly like the official CLI's deserializeMessages
                # (strip non-string text blocks, drop frames left empty) so an
                # interrupted-stream artifact can't desync the tool_use↔
                # tool_result pairing the Messages API enforces.
                sanitized = _sanitize_replay_messages(api_messages)
                if sanitized:
                    messages.extend(sanitized)
                else:
                    # Everything was an artifact — fall back to the flattened
                    # display text (also poison-stripped) so the turn isn't
                    # lost entirely, unless it too was nothing but XML.
                    disp = _strip_display_text_tool_call(row.get("content"))
                    if disp:
                        messages.append({"role": "assistant", "content": disp})
            else:
                # Old / display-only row: replay the flattened assistant text,
                # with any text-form tool-call poison stripped.
                disp = _strip_display_text_tool_call(row.get("content"))
                if disp:
                    messages.append({"role": "assistant", "content": disp})
            continue
        # user row — attribute past turns to their speaker so resume can tell
        # apart multiple admins sharing a channel. The Messages API has no author
        # field on the user role, so we prepend it into the content. Deterministic
        # so the cached prefix stays stable; only top-level user turns (plain
        # strings) get the prefix — tool_result turns live inside api_messages.
        # ADR-0078: a row that recorded the turn as sent replays those exact
        # bytes — the sent turn already carries the speaker header and the
        # channel delta, so neither prefix is added again. Honoured whatever
        # HISTORY_PERSIST_SENT_USER_TURN says now: flipping the write flag off
        # must not rewrite rows already in the cached prefix. The read-side
        # switch HISTORY_REPLAY_SENT_USER_TURN=0 ignores stored turns. Only the
        # caller's own rows replay as sent: another speaker's stored turn
        # carries that speaker's recall and trusted context.
        sent = (
            row.get("sent_content")
            if replay_sent and caller and row.get("author_id") == caller
            else None
        )
        if isinstance(sent, str) and sent:
            content = sent
            sent_texts.append(sent)
        else:
            content = row["content"]
            author = row.get("author")
            if isinstance(author, str) and author:
                content = f"[発言者: {author}]\n{content}"
            # ADR-0070: replay the channel delta this turn saw, ahead of the
            # turn (like context_snapshot) so a later turn never loses it.
            if row.get("channel_delta"):
                from services.channel_context import replay_prefix

                prefix = replay_prefix(row["channel_delta"])
                if prefix:
                    content = f"{prefix}\n\n{content}"
        messages.append({"role": "user", "content": content})
        # ADR-0079: the effort marker this turn was sent with, verbatim. Only
        # rows whose request carried one stored it; nothing is derived here.
        marker = stored_effort_marker(row.get("effort_marker"))
        if marker is not None:
            messages.append(marker)
    # Final Yy8-style pairing sweep over the assembled window (audit #2):
    # whatever the per-row sanitization dropped, no tool_use may reach the
    # API without its tool_result and vice versa.
    messages = _prune_orphan_tool_blocks(messages)
    return ReplayLoad(
        messages, latest_snapshot, latest_snapshot_ts, coverage, reanchored,
        tuple(sent_texts),
    )


# `LazyHistory` and `load_all_history` were removed in Phase D — they were
# referenced only by tests, never by production code (bot.py calls
# load_history_channel directly via asyncio.to_thread). Eager startup-time
# scanning of every JSONL file blocked the event loop and the LazyHistory
# dict was never consulted on the hot path.


# ---------------------------------------------------------------------------
# History integrity (free-code: deserializeMessagesWithInterruptDetection)
# ---------------------------------------------------------------------------
def trim_history(
    history: list[dict], max_pairs: int = MAX_MESSAGES_PER_CHANNEL
) -> None:
    """Trim history to max_pairs user/assistant exchanges, keeping pairs intact.

    The previous implementation walked `start` forward to find a user-role
    boundary with no upper bound. When the tail happened to be all-assistant
    (e.g. retry storms that re-appended bot replies), `start` would walk to
    `len(history)` and the subsequent `del history[:start]` would wipe the
    entire conversation context for that channel. We now bound the forward
    scan and fall back to the most recent user message so history is never
    fully deleted.
    """
    max_entries = max_pairs * 2
    if len(history) <= max_entries:
        return
    start = len(history) - max_entries
    # Forward scan: at most 2 positions, never past the keep window itself.
    scan_limit = min(start + 2, len(history))
    while start < scan_limit and history[start]["role"] != "user":
        start += 1
    if start >= len(history) or history[start]["role"] != "user":
        # Forward scan exhausted without finding a user boundary. Fall back
        # to the latest user message anywhere in the history so the tail
        # always contains at least one complete pair instead of getting
        # wiped entirely.
        fallback = len(history) - 1
        while fallback >= 0 and history[fallback]["role"] != "user":
            fallback -= 1
        start = max(0, fallback)
    del history[:start]


def fix_history_integrity(history: list[dict]) -> None:
    """Ensure history starts with user and ends with assistant."""
    # Remove trailing user message (incomplete exchange)
    if history and history[-1]["role"] == "user":
        history.pop()
    # Find first user message and remove everything before it
    first_user = 0
    while first_user < len(history) and history[first_user].get("role") != "user":
        first_user += 1
    if first_user > 0:
        del history[:first_user]
