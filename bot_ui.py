"""Status / spinner UI controller for on_message (R2).

Owns the single status message (⏳ 考え中... → spinner → final edit/delete)
that previously lived as ~250 lines of closures + shared locals inside
on_message. State moves into fields; the edit/animate logic is verbatim.

Design (external review consensus, 2026-07-04): the renderer never touches
spinner internals — it calls ``await status.reposition()`` after appending
content, and this class owns everything about the status message.
"""

from __future__ import annotations

import asyncio
from collections import deque
import inspect
import logging
import os
import time

import discord

from services.claude_api.progress import ProgressSpinner, _fmt_tokens, SPINNER_EMOJI
from services.correlation import get_request_id
from services.job_state import JobPhase
from services import turn_timing
from utils.discord_edit import RepostBudget, edit_or_repost
from utils.markdown_parser import (
    TableSegment,
    MathSegment,
    format_math_for_discord,
    split_settled,
    first_block_span,
)
from utils.math_presentation import latex_to_discord_text
from utils.math_renderer import render_math_image
from utils.response_sanitizer import strip_numeric_inline_code
from utils.table_renderer import render_table_image

log = logging.getLogger(__name__)

STATUS_INTERVAL_S = 2.0
SPIN_INTERVAL_S = 1.0  # ≈ Discord's sustainable single-message edit rate
# Upper bound for a writer waiting on the background initial status reply.
INITIAL_REPLY_WAIT_S = 5.0
# Upper bound for a cleanup waiting on queued reaction operations.
REACTION_CLEAR_WAIT_S = 5.0


def ack_background_enabled() -> bool:
    # TURN_ACK_BACKGROUND_ENABLED: "1" (default) posts the initial status reply,
    # the ⏳/👀 reactions and the guild-context receipt in background tasks so
    # recall starts without waiting for Discord; "0" restores the old serial
    # awaits before ticket.wait().
    return os.environ.get("TURN_ACK_BACKGROUND_ENABLED", "1") == "1"


def stream_render_decoupled() -> bool:
    # STREAM_RENDER_DECOUPLED: "1" (default) renders the text / plan / scratch
    # stream previews in one pump task per LiveRenderer, so the model stream
    # never waits for Discord; "0" restores the inline, throttled renders.
    return os.environ.get("STREAM_RENDER_DECOUPLED", "1") == "1"


class StatusController:
    """Latest-wins status updates + CLI-style animated spinner.

    One instance per on_message invocation. All Discord writes to the status
    message go through this object, so there is exactly one writer.
    """

    def __init__(self, message: "discord.Message", *, track_task) -> None:
        self.message = message
        self.status_msg: "discord.Message | None" = None
        self._track_task = track_task

        # Status updater (latest-wins, 2s rate limit).
        self._last_status_update = 0.0
        self._pending_status: dict = {"text": None, "task": None}
        self._write_lock = asyncio.Lock()
        self._revision = 0
        self._terminal = False

        # Claude-Code-CLI-style animated spinner. CADENCE = 1 char / second —
        # a HARD Discord limit (per-message edit bucket ~5/5s ≈ 1/s sustained);
        # see scripts/spinner_capture.py + measure_edit_ratelimit.py for the
        # empirical freezes at faster cadences. Continuous motion comes from
        # SPINNER_EMOJI (animated application emoji, free).
        self._spinner = ProgressSpinner()
        self.prog: dict = {"tokens": 0}  # live output-token count (set by tool_loop)
        self.spin: dict = {"on": False, "action": "", "start": 0.0}
        # Vestigial guard, kept False: status_msg is the spinner only — the
        # response is always a fresh reply now (in-place-repurpose removed
        # 2026-06-22: it made the spinner vanish at generation start and put
        # the reply in the wrong timeline slot).
        self.consumed = {"v": False}
        self._animator_task: "asyncio.Task | None" = None
        self._owned_tasks: set[asyncio.Task] = set()
        self._closed = False
        # #125: a deleted status message is re-posted (max 2× per turn).
        self._reposts = RepostBudget()
        # #151 A7: the initial reply may be in flight in a tracked task.
        # Writers wait for it under _write_lock, at most INITIAL_REPLY_WAIT_S
        # per turn in total; a reply that lands after a terminal writer gave
        # up on it, or after close(), deletes itself.
        self._initial_task: "asyncio.Task | None" = None
        self._initial_landed = False
        self._initial_gave_up = False
        self._initial_abandoned = False

    def _spawn(self, coro, *, name: str) -> asyncio.Task | None:
        if self._closed:
            close = getattr(coro, "close", None)
            if close is not None:
                close()
            return None
        task = self._track_task(coro, name=name)
        self._owned_tasks.add(task)
        task.add_done_callback(self._owned_tasks.discard)
        return task

    # ── lifecycle ──────────────────────────────────────────────────────────
    async def initial_reply(
        self, *, was_queued: bool, wait_pos: int = 1, background: bool = False
    ) -> None:
        if self._closed:
            return
        if background:
            # Do not await Discord: the turn proceeds to recall while the
            # reply is posted. Never cancelled (see close()).
            coro = self._post_initial(was_queued, wait_pos)
            try:
                self._initial_task = self._track_task(
                    coro, name="status_initial_reply"
                )
                return
            except RuntimeError:
                # The runtime is shutting down and refuses new tasks: post
                # inline, as with the flag off.
                coro.close()
        try:
            if was_queued:
                self.status_msg = await self.message.reply(f"⏳ 待機中({wait_pos}番目)")
            else:
                self.status_msg = await self.message.reply("⏳ 考え中...")
        except discord.errors.HTTPException:
            self.status_msg = None

    async def _post_initial(self, was_queued: bool, wait_pos: int) -> None:
        try:
            if was_queued:
                posted = await self.message.reply(f"⏳ 待機中({wait_pos}番目)")
            else:
                posted = await self.message.reply("⏳ 考え中...")
        except discord.errors.HTTPException:
            return  # as before: no status message for this turn
        if self._closed or self._initial_abandoned:
            # Nobody will edit or delete it any more: remove the orphan.
            try:
                await posted.delete()
            except discord.errors.HTTPException:
                pass
            return
        self.status_msg = posted
        self._initial_landed = True

    def _initial_pending(self) -> bool:
        task = self._initial_task
        return task is not None and not task.done()

    async def _await_initial(self, *, abandon: bool) -> bool:
        """Wait (bounded, never cancelling) for a background initial reply.

        Returns False when it is still in flight. Once one wait has run out,
        later callers do not wait again. ``abandon`` (terminal writers and
        close) makes a reply that is still in flight delete itself when it
        lands.
        """
        task = self._initial_task
        if task is None or task.done():
            return True
        if not self._initial_gave_up:
            await asyncio.wait({task}, timeout=INITIAL_REPLY_WAIT_S)
            # Decide on task.done() itself, with no await in between, so a
            # reply that completes at the bound is either seen here or sees
            # the abandon flag when it resumes.
            if task.done():
                return True
            self._initial_gave_up = True
        if abandon:
            self._initial_abandoned = True
        return False

    def has_status_message(self) -> bool:
        """True when the status message exists or is still being posted."""
        return self.status_msg is not None or self._initial_pending()

    async def _deliver_note(self, text: str) -> None:
        """Post a terminal note that has no status message to land on."""
        try:
            await self.message.reply(text)
            return
        except discord.errors.HTTPException as exc:
            log.warning("terminal note reply failed, sending instead: %s", exc)
        try:
            await self.message.channel.send(text)
        except discord.errors.HTTPException as exc:
            log.warning("terminal note could not be delivered: %s", exc)

    def spin_start(self, *, mode: str) -> None:
        """Start the animator; it owns status_msg until spin_stop()."""
        if self._closed or self._terminal:
            return
        self.spin["on"] = True
        self.spin["start"] = time.monotonic()
        coro = self._animate_gif() if mode == "gif" else self._animate()
        self._animator_task = self._spawn(coro, name="status_spinner")

    def spin_stop(self) -> None:
        """Hand status_msg back to the normal (throttled) flow."""
        self.spin["on"] = False
        if self._animator_task is not None:
            self._animator_task.cancel()

    async def reposition(self) -> None:
        """Keep the spinner pinned at the BOTTOM of the reply while generating.

        When a new content message is appended below it, re-post the spinner
        so it stays the last message. Order: send NEW → reassign status_msg →
        delete OLD, so the animator (which reads status_msg every frame) never
        edits a just-deleted message (the stray frame between is swallowed by
        the HTTPException guards). No-op once generation ends or if the
        spinner is gone.
        """
        if (
            self._closed
            or self._terminal
            or not self.spin["on"]
            or (self.status_msg is None and not self._initial_pending())
        ):
            return
        async with self._write_lock:
            await self._await_initial(abandon=False)
            if (
                self._closed
                or self._terminal
                or not self.spin["on"]
                or self.status_msg is None
            ):
                return
            old = self.status_msg
            try:
                new = await self.message.channel.send(self._spin_body())
            except discord.errors.HTTPException:
                return
            # edit_final() establishes its terminal fence before waiting for
            # this lock.  If that happened during channel.send(), never swap a
            # fresh spinner in after the terminal message was selected.
            if self._closed or self._terminal or not self.spin["on"]:
                try:
                    await new.delete()
                except discord.errors.HTTPException:
                    pass
                return
            self.status_msg = new
            try:
                await old.delete()
            except discord.errors.HTTPException:
                pass

    async def edit_final(self, text: str) -> None:
        """Commit one terminal edit after fencing every older status writer."""
        if self._closed or self._terminal:
            return
        # Establish the fence before any await.  Existing edits that already
        # hold _write_lock finish first; queued/delayed/spinner edits observe
        # _terminal after they acquire it and are discarded.  The terminal
        # edit therefore always lands last.
        self._terminal = True
        self._revision += 1
        self.cancel_pending()
        self.spin_stop()
        written = await self._write_status(content=text, terminal=True)
        if (
            not written
            and self.status_msg is None
            and self._initial_task is not None
            and not self._initial_landed
        ):
            # The background initial reply failed or was still in flight at
            # the bound (it deletes itself when it lands): the note would be
            # lost, so post it on its own.
            await self._deliver_note(text)

    def cancel_pending(self) -> None:
        """Cancel any pending delayed status edit (success path, pre-delete)."""
        pending = self._pending_status.get("task")
        if pending and not pending.done():
            pending.cancel()
            self._pending_status["task"] = None

    async def delete_if_alive(self) -> None:
        """Success path: remove the status message (unless repurposed)."""
        if self._closed or self._terminal:
            return
        self._terminal = True
        self._revision += 1
        self.cancel_pending()
        self.spin_stop()
        async with self._write_lock:
            await self._await_initial(abandon=True)
            status_message = self.status_msg
            if status_message is None or self.consumed["v"]:
                return
            self.status_msg = None
            try:
                await status_message.delete()
            except discord.errors.HTTPException:
                pass

    async def close(self) -> None:
        """Fence late edits and cancel/await every status-owned task once."""
        if self._closed:
            return
        self._closed = True
        self._terminal = True
        self._revision += 1
        self.spin["on"] = False
        tasks = list(self._owned_tasks)
        pending = self._pending_status.get("task")
        if pending is not None and pending not in tasks:
            tasks.append(pending)
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._owned_tasks.clear()
        self._pending_status["task"] = None
        self._animator_task = None
        # Never cancel an in-flight initial reply: a cancelled POST can still
        # create the message. _closed is set, so a late one deletes itself.
        await self._await_initial(abandon=True)

    # ── status text (latest-wins, throttled) ───────────────────────────────
    async def update(self, text: str) -> None:
        """Latest-wins status updater with 2s rate limit.

        Never drops the most recent text: if called within the cool-down,
        schedule a delayed edit (cancelling any previously pending one).
        Discord message limit is 2000 chars — truncate to stay safe.
        """
        if self._closed or self._terminal:
            return
        if len(text) > 1990:
            text = text[:1990] + "…"
        self._revision += 1
        revision = self._revision
        # While the animator owns status_msg, route phase/tool labels into its
        # transient "action" line instead of editing directly (avoids two
        # writers fighting over one message). Plain thinking/generating
        # indicators clear the action so the shimmer shows through.
        if self.spin["on"]:
            self.spin["action"] = "" if text[:1] in ("💭", "📝") else text
            return
        now_mono = time.monotonic()
        elapsed = now_mono - self._last_status_update
        if elapsed >= STATUS_INTERVAL_S:
            pending = self._pending_status.get("task")
            if pending and not pending.done():
                pending.cancel()
                self._pending_status["task"] = None
            self._last_status_update = now_mono
            # Fire-and-forget so the streaming loop isn't blocked on Discord I/O.
            self._spawn(self._do_edit(text, revision), name="status_edit")
            return
        # Too soon: remember latest text, schedule a single delayed edit.
        self._pending_status["text"] = text
        pending = self._pending_status.get("task")
        if pending and not pending.done():
            pending.cancel()
        self._pending_status["task"] = self._spawn(
            self._delayed_edit(text, STATUS_INTERVAL_S - elapsed, revision),
            name="status_delayed_edit",
        )

    async def _write_status(
        self,
        *,
        content: str,
        attachments=None,
        revision: int | None = None,
        terminal: bool = False,
    ) -> bool:
        """Serialize edits and reject stale/non-terminal writes after a fence."""
        kwargs = {"content": content}
        if attachments is not None:
            kwargs["attachments"] = attachments
        async with self._write_lock:
            await self._await_initial(abandon=terminal)
            if (
                self._closed
                or self.status_msg is None
                or self.consumed["v"]
                or (self._terminal and not terminal)
                or (revision is not None and revision != self._revision)
            ):
                return False
            current = self.status_msg
            # NotFound → re-post at the bottom and swap status_msg (#125), so
            # the spinner and the terminal message survive a mid-turn delete.
            result = await edit_or_repost(
                current,
                channel=self.message.channel,
                budget=self._reposts,
                label="status",
                fallback_content="⏳",
                **kwargs,
            )
            if result is None:
                if self._reposts.abandoned(current):
                    self.status_msg = None  # re-post limit hit: stop quietly
                return False
            self.status_msg = result
        return True

    async def _do_edit(self, text: str, revision: int) -> None:
        # status_msg was repurposed as the response body, terminally edited, or
        # superseded by a newer revision — do not clobber it.
        await self._write_status(content=text, revision=revision)

    async def _delayed_edit(self, text: str, delay: float, revision: int) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        self._last_status_update = time.monotonic()
        self._pending_status["task"] = None
        await self._do_edit(text, revision)

    # ── spinner rendering ───────────────────────────────────────────────────
    def _spin_body(self) -> str:
        elapsed = time.monotonic() - self.spin["start"]
        action = self.spin["action"]
        if action:
            prefix = f"{SPINNER_EMOJI} " if SPINNER_EMOJI else ""
            body = f"{prefix}{action}  ({int(elapsed)}s"
            if self.prog["tokens"]:
                body += f" · ↑ {_fmt_tokens(self.prog['tokens'])} tokens"
            return body + ")"
        return self._spinner.render(
            elapsed_s=elapsed,
            tokens=self.prog["tokens"],
            interrupt_hint="/abort で中断",
        )

    async def _spin_edit(self, text: str) -> None:
        await self._write_status(content=text)

    async def _animate(self) -> None:
        next_frame = time.monotonic()
        while self.spin["on"]:
            if self.status_msg is not None:
                # Serial: await this edit, THEN advance one char. Stepping only
                # after the edit lands guarantees each visible frame moves the
                # bold window by exactly one position (never skips → no
                # stutter), with zero task-spawn churn.
                try:
                    await self._spin_edit(self._spin_body())
                except asyncio.CancelledError:
                    break
                self._spinner.step()
            # Wall-clock cadence: pace to SPIN_INTERVAL_S when edits are fast;
            # if an edit ran long, delay clamps to 0 and the grid resyncs (the
            # loop then runs at the edit rate, still one step per frame).
            next_frame += SPIN_INTERVAL_S
            delay = next_frame - time.monotonic()
            if delay < 0:
                next_frame = time.monotonic()
                delay = 0.0
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                break

    async def _animate_gif(self) -> None:
        # Option B (SPINNER_MODE=gif): the WHOLE status line (gerund word +
        # elapsed/tokens) is baked into one seamlessly-looping bold-shimmer GIF
        # attachment with empty message content — so it's a single block (no
        # line break) at Discord's text size. The client loops the GIF for free,
        # re-uploaded once a second (≈ Discord's sustainable edit rate) with a
        # fresh word + ticking counters; each GIF is a one-second forward bold
        # sweep, so the word visibly shimmers and the seconds advance every tick.
        # While a tool runs (spin["action"]) we switch to a plain text line and
        # drop the GIF, restoring it when the action clears.
        import os as _os
        from services.claude_api.progress import pick_word
        from services.claude_api.spinner_gif import render_status_gif, _CACHE_DIR

        REFRESH_S = 1.0
        gif_path = _os.path.join(_CACHE_DIR, f"status_{self.message.channel.id}.gif")
        state = {"mode": None, "action": None, "last_refresh": 0.0}
        next_frame = time.monotonic()

        def _meta() -> str:
            elapsed = int(time.monotonic() - self.spin["start"])
            parts = [f"{elapsed}s"]
            if self.prog["tokens"]:
                parts.append(f"↑ {_fmt_tokens(self.prog['tokens'])} tokens")
            parts.append("/abort で中断")
            return f"({' · '.join(parts)})"

        async def _refresh_gif(meta: str) -> None:
            try:
                path = await asyncio.to_thread(
                    render_status_gif,
                    pick_word(),
                    meta,
                    gif_path,
                )
            except Exception as exc:
                log.warning(
                    "[rid=%s] status gif render failed: %s", get_request_id(), exc
                )
                if await self._write_status(content=f"⏳ {meta}"):
                    state["mode"] = "text"
                return
            f = discord.File(path)
            try:
                if await self._write_status(content="", attachments=[f]):
                    state["mode"] = "gif"
                    state["last_refresh"] = time.monotonic()
            finally:
                f.close()

        while self.spin["on"]:
            if self.status_msg is not None:
                meta = _meta()
                action = self.spin["action"]
                try:
                    if action:
                        # tool running → plain text line, drop the gif
                        changed = state["mode"] != "action" or state["action"] != action
                        if (
                            changed
                            or time.monotonic() - state["last_refresh"] >= REFRESH_S
                        ):
                            if state["mode"] == "gif":
                                # clear the gif attachment when leaving gif mode
                                edited = await self._write_status(
                                    content=f"{action}  {meta}", attachments=[]
                                )
                            else:
                                edited = await self._write_status(
                                    content=f"{action}  {meta}"
                                )
                            if edited:
                                state["mode"] = "action"
                                state["action"] = action
                                state["last_refresh"] = time.monotonic()
                    else:
                        state["action"] = None
                        # Refresh every tick (~1s): new sweep + ticking counters.
                        await _refresh_gif(meta)
                except discord.errors.HTTPException:
                    pass
                except asyncio.CancelledError:
                    break
            next_frame += SPIN_INTERVAL_S
            delay = next_frame - time.monotonic()
            if delay < 0:
                next_frame = time.monotonic()
                delay = 0.0
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                break


class ReactionMarker:
    """The ⏳/👀 reactions on the user's message (#151 A7).

    With ``spawn`` (TURN_ACK_BACKGROUND_ENABLED) every add / swap / removal is
    one link of a per-message chain of tracked tasks: each link awaits the
    previous one, so a removal can never run ahead of its add. Without it the
    operations are awaited inline exactly as before.
    """

    MARKERS = ("⏳", "\U0001f440")

    def __init__(self, message: "discord.Message", *, spawn=None) -> None:
        self.message = message
        self._spawn = spawn
        self._tail: "asyncio.Task | None" = None

    async def _add(self, emoji: str) -> None:
        try:
            await self.message.add_reaction(emoji)
        except discord.errors.HTTPException:
            pass

    async def _swap(self, old: str, new: str, user) -> None:
        try:
            await self.message.remove_reaction(old, user)
            await self.message.add_reaction(new)
        except discord.errors.HTTPException:
            pass

    async def _remove_all(self, user) -> None:
        for marker in self.MARKERS:
            try:
                await self.message.remove_reaction(marker, user)
            except (discord.errors.HTTPException, AttributeError):
                pass

    def _chain(self, operation) -> "asyncio.Task":
        previous = self._tail

        async def link():
            if previous is not None:
                await asyncio.wait({previous})
            await operation()

        self._tail = self._spawn(link(), name="reaction_marker")
        return self._tail

    async def add(self, emoji: str) -> None:
        if self._spawn is None:
            await self._add(emoji)
        else:
            self._chain(lambda: self._add(emoji))

    async def swap(self, old: str, new: str, user) -> None:
        if self._spawn is None:
            await self._swap(old, new, user)
        else:
            self._chain(lambda: self._swap(old, new, user))

    async def clear(self, user) -> None:
        """Remove both markers after every queued operation (bounded wait)."""
        if self._spawn is None:
            await self._remove_all(user)
            return
        # The removal stays queued behind the adds even if the bound expires
        # or this turn is cancelled, so no marker can be left behind.
        removal = self._chain(lambda: self._remove_all(user))
        await asyncio.wait({removal}, timeout=REACTION_CLEAR_WAIT_S)


async def clear_reactions(marker: "ReactionMarker | None", message, user) -> None:
    """Remove the ⏳/👀 markers, through ``marker`` when one was created."""
    await (marker if marker is not None else ReactionMarker(message)).clear(user)


class LiveRenderer:
    """In-stream renderer for the model's live narration (R3).

    Extracted verbatim from the ~260 lines of closures that lived inside
    on_message. Owns the incremental table/$$/$ block rendering, editable
    live-tail prose drafts, the held open-block placeholder, and the
    debounced parallel tool-call notice. One instance per on_message call.

    Design (external review consensus, 2026-07-04):
      * ``settled`` stays a monotonically increasing INTEGER offset
        (``self._emitted["upto"]``), never a string.
      * The renderer never touches spinner internals — it calls
        ``await self._status.reposition()`` after appending content.
      * Behaviour is byte-for-byte the original: throttle intervals, split
        limits, placeholder wording, image cleanup, exception handling and
        log strings are all preserved. No new locking / queueing.

    ``split_message`` is injected (not imported) because the test-suite
    patches ``bot.split_message``; on_message binds the (possibly patched)
    module global and passes it in at construction time.
    """

    # Same constants the closures used (kept verbatim).
    LIVE_DRAFT_LIMIT = 1880
    STREAM_EDIT_INTERVAL_S = 1.5
    DISCORD_HARD_CAP = 1990
    TOOL_BATCH_WINDOW_S = 0.08
    TOOL_NOTICE_MAX_LINES = 8
    SCRATCH_PREVIEW_TAIL_CHARS = 1500
    # #151 B9 pump: a slot's second render follows its first after this short
    # delay, later ones keep STREAM_EDIT_INTERVAL_S; aclose() waits this long.
    STREAM_FIRST_FOLLOWUP_S = 0.5
    PUMP_CLOSE_WAIT_S = 5.0

    def __init__(
        self,
        message: "discord.Message",
        status: "StatusController",
        *,
        track_task,
        job,
        split_message,
        math_presentation_mode: str = "legacy",
        delivery_callback=None,
    ) -> None:
        self.message = message
        self._status = status
        self._track_task = track_task
        self._job = job
        self._split_message = split_message
        self._adaptive_math = math_presentation_mode == "adaptive"
        self._delivery_callback = delivery_callback

        # ── shared streaming state (was nonlocal / dict cells in on_message) ──
        self._live_sent_any = {"v": False}
        self._acc = {"committed": "", "last_edit": 0.0}  # raw prose across all turns
        self._emitted = {"upto": 0}  # raw offset finalized (immutable)
        self._draft_msgs: list["discord.Message"] = []  # editable live-tail prose msgs
        self._placeholder: dict = {"msg": None}  # held open-block placeholder
        self._rendered_images: list[str] = []  # temp image paths to clean up
        self._rendered_image_message_ids: dict[str, int] = {}
        self._delivery_message_ids: list[int] = []
        self._first_reply = {"done": False}  # first content msg replies to user
        self._render_lock = asyncio.Lock()
        # #125: deleted live messages are re-posted (max 2× per logical
        # message per turn). _content_lost records an immutable piece that
        # never landed; final_delivered is False then, so publish falls back.
        self._reposts = RepostBudget()
        self._content_lost = False
        self._final_rendered = False

        # ── parallel tool-call notice state ──────────────────────────────────
        self._tool_notice_state: dict = {"msg": None, "lines": [], "task": None}

        # ── Scratchpad live-preview state ─────────────────────────────────────
        # One live message per turn showing the in-progress Scratchpad write,
        # throttled like stream_preview. On block close it collapses into a
        # 1-line subtext summary instead of leaving the full draft behind.
        self._scratch_state: dict = {
            "msg": None,
            "last_edit": 0.0,
            "section": None,
            "summary": [],
        }

        # ── Plan/Verify live-preview state ───────────────────────────────────
        # One live message showing the in-progress thinking (計画) or verifier
        # (検証) narration, throttled like scratch. On block close it collapses
        # into 1-line subtext summaries (capped) instead of leaving raw
        # reasoning behind.
        self._plan_state: dict = {
            "msg": None,
            "last_edit": 0.0,
            "kind": None,
            "summary": [],
        }

        # ── #151 B9: stream-preview pump ─────────────────────────────────────
        # Previews only store their latest value (one slot per kind) and wake
        # one task, which renders the slots and the queued finalize ops in
        # arrival order. A commit / final render bumps the text generation so
        # no older text preview can render after it.
        self._decoupled = stream_render_decoupled()
        self._pump_ops: deque[dict] = deque()
        self._open_slots: dict[str, dict] = {}
        self._pump_wake = asyncio.Event()
        self._pump_task: asyncio.Task | None = None
        self._pump_closed = False
        # Set while no op is queued or running; settle_stream() waits on it.
        self._pump_idle = asyncio.Event()
        self._pump_idle.set()
        self._text_generation = 0
        self._cadence = {
            kind: {"renders": 0, "last": 0.0} for kind in ("text", "plan", "scratch")
        }

    # ── public read-only accessors (bot.py reads these after the turn) ───────
    @property
    def live_sent_any(self) -> bool:
        return self._live_sent_any["v"]

    @property
    def committed(self) -> str:
        return self._acc["committed"]

    @property
    def rendered_images(self) -> list[str]:
        return self._rendered_images

    @property
    def rendered_image_message_ids(self) -> dict[str, int]:
        return self._rendered_image_message_ids

    @property
    def delivery_message_ids(self) -> list[int]:
        return list(self._delivery_message_ids)

    @property
    def final_delivered(self) -> bool:
        """True once the final render landed in full (every chunk acked)."""
        return self._final_rendered and not self._content_lost

    @property
    def tool_notice_task(self):
        return self._tool_notice_state.get("task")

    @property
    def tool_notice_msg(self):
        return self._tool_notice_state.get("msg")

    def clear_tool_notice_msg(self) -> None:
        self._tool_notice_state["msg"] = None

    def held_message_ids(self) -> set[int]:
        """IDs of every message this running turn owns (live UI + delivered
        content). Bulk deletes skip them so a purge never eats the reply
        that is being generated (#125)."""
        held = [
            *self._draft_msgs,
            self._placeholder.get("msg"),
            self._tool_notice_state.get("msg"),
            self._scratch_state.get("msg"),
            self._plan_state.get("msg"),
            getattr(self._status, "status_msg", None),
        ]
        ids = {m.id for m in held if isinstance(getattr(m, "id", None), int)}
        ids.update(self._delivery_message_ids)
        return ids

    # ── content sending ─────────────────────────────────────────────────────
    async def _send_content(self, text: str | None = None, *, file=None, on_sent=None):
        """Send one content message; the first one replies to the user's.

        The response is ALWAYS a fresh message (reply for the first chunk,
        channel.send after) — never an in-place edit of the spinner's
        status_msg. Repurposing status_msg made the spinner vanish the
        instant generation began and, worse, dropped the reply into the
        spinner's OLD timeline slot, so a reply sent mid-generation landed
        above newer messages (haroin, 2026-06-22). The spinner keeps
        running in its own status_msg and is deleted when the turn ends.

        ``on_sent`` records the message synchronously as soon as Discord
        returns it, before any other await.
        """
        if self._decoupled:
            # #151 B9: aclose() may cancel the pump mid-render. The post and
            # its bookkeeping run in their own task, so a message Discord
            # created is always recorded even when the caller is cancelled
            # (it stops waiting at once; aclose never hangs on it).
            coro = self._post_content(text, file=file, on_sent=on_sent)
            try:
                post = self._track_task(coro, name="live_content_post")
            except RuntimeError:
                coro.close()
                m = await self._post_content(text, file=file, on_sent=on_sent)
            else:
                m = await asyncio.shield(post)
        else:
            m = await self._post_content(text, file=file, on_sent=on_sent)
        if m is None:
            return None
        await self._status.reposition()
        return m

    async def _post_content(self, text: str | None = None, *, file=None, on_sent=None):
        try:
            if not self._first_reply["done"]:
                self._first_reply["done"] = True
                rest_start = time.monotonic()
                m = await (
                    self.message.reply(file=file)
                    if file is not None
                    else self.message.reply(text)
                )
                turn_timing.mark("first_draft_sent")
                turn_timing.record(
                    "first_draft_rest_ms", int((time.monotonic() - rest_start) * 1000)
                )
            else:
                m = await (
                    self.message.channel.send(file=file)
                    if file is not None
                    else self.message.channel.send(text)
                )
        except discord.errors.HTTPException as exc:
            log.warning("[rid=%s] content send failed: %s", get_request_id(), exc)
            return None
        if on_sent is not None:
            on_sent(m)
        await self._register_delivery(m)
        return m

    async def _register_delivery(self, m, *, replaces=None) -> None:
        """Record an acked content message; ``replaces`` is the deleted
        message it was re-posted for (its id is swapped in place)."""
        self._live_sent_any["v"] = True
        message_id = getattr(m, "id", None)
        old_id = getattr(replaces, "id", None)
        if (
            old_id is not None
            and message_id is not None
            and old_id in self._delivery_message_ids
            and message_id not in self._delivery_message_ids
        ):
            self._delivery_message_ids[self._delivery_message_ids.index(old_id)] = (
                message_id
            )
        elif message_id is not None and message_id not in self._delivery_message_ids:
            self._delivery_message_ids.append(message_id)
        if self._delivery_callback is not None:
            result = self._delivery_callback(m)
            if inspect.isawaitable(result):
                await result

    def _mark_lost(self, what: str) -> None:
        if not self._content_lost:
            log.warning(
                "[rid=%s] live %s did not land; final delivery incomplete",
                get_request_id(),
                what,
            )
        self._content_lost = True

    def _present_prose(self, text: str) -> str:
        """Transform raw prose without changing the stream's raw offsets."""
        if self._adaptive_math:
            text = format_math_for_discord(text)
        return strip_numeric_inline_code(text)

    def _disp(self, text: str) -> str:
        """Apply the final per-message Discord hard cap."""
        if len(text) > self.DISCORD_HARD_CAP:
            text = text[: self.DISCORD_HARD_CAP - 1] + "…"
        return text

    async def _draft_live(self, prose: str, *, verify: bool = False) -> bool:
        """Render trailing prose into the editable draft messages, edits in
        place and appends as the tail grows. Idempotent (skips unchanged).

        Returns True when every chunk is acked. A draft chunk deleted
        mid-turn is re-posted together with every chunk after it (#125).
        ``verify`` (freeze time) also checks that skipped, unchanged chunks
        still exist — an unchanged chunk is never edited, so its deletion
        would otherwise go unnoticed."""
        prose = (prose or "").strip("\n")
        presented = self._present_prose(prose)
        chunks = await asyncio.to_thread(
            self._split_message,
            presented,
            self.LIVE_DRAFT_LIMIT,
            numbered=False,
        )
        display_chunks = [self._disp(chunk) for chunk in chunks if chunk.strip()]
        landed = True
        for i, disp in enumerate(display_chunks):
            if i < len(self._draft_msgs):
                existing = self._draft_msgs[i]
                if getattr(existing, "content", None) == disp and (
                    not verify or await self._still_exists(existing)
                ):
                    continue
                result = await edit_or_repost(
                    existing,
                    channel=self.message.channel,
                    budget=self._reposts,
                    label="live draft",
                    content=disp,
                )
                if result is None:
                    landed = False
                elif result is not existing:
                    tail_ok = await self._repost_draft_tail(i, result, display_chunks)
                    return landed and tail_ok
            else:
                sent = await self._send_content(disp, on_sent=self._draft_msgs.append)
                if sent is None:
                    return False

        stale = self._draft_msgs[len(display_chunks) :]
        for message in stale:
            try:
                await message.delete()
            except discord.errors.HTTPException:
                pass
        if stale:
            del self._draft_msgs[len(display_chunks) :]
        return landed

    async def _still_exists(self, msg) -> bool:
        """GET the message (no "(edited)" mark). Only a NotFound counts as
        gone; any other outcome assumes it is still there."""
        try:
            await self.message.channel.fetch_message(msg.id)
        except discord.errors.NotFound:
            return False
        except Exception as exc:
            log.debug("[rid=%s] draft existence check skipped: %s", get_request_id(), exc)
        return True

    async def _repost_draft_tail(
        self, index: int, reposted, display_chunks: list[str]
    ) -> bool:
        """Chunk ``index`` was deleted and re-posted at the channel bottom.
        Re-send chunks index+1.. after it so the order holds, then delete
        their old copies (already-gone ones are ignored)."""
        gone = self._draft_msgs[index]
        self._draft_msgs[index] = reposted
        await self._register_delivery(reposted, replaces=gone)
        moved = self._draft_msgs[index + 1 :]
        del self._draft_msgs[index + 1 :]
        moved_ids = {getattr(m, "id", None) for m in moved}
        self._delivery_message_ids = [
            mid for mid in self._delivery_message_ids if mid not in moved_ids
        ]
        landed = True
        for offset, disp in enumerate(display_chunks[index + 1 :]):
            sent = await self._send_content(disp, on_sent=self._draft_msgs.append)
            if sent is None:
                landed = False
                break
            if offset < len(moved):
                self._reposts.carry(moved[offset], sent)
        for old in moved:
            try:
                await old.delete()
            except discord.errors.HTTPException:
                pass
        await self._status.reposition()
        return landed

    async def _finalize_text(self, prose: str) -> None:
        """Freeze the live-tail prose as immutable messages: render it once
        more, then stop tracking those messages (no further edits). Reuses
        the existing draft messages — never re-sends, so no duplication."""
        if not await self._draft_live(prose, verify=True):
            self._mark_lost("prose")
        self._draft_msgs.clear()

    async def _show_placeholder(self) -> None:
        if self._placeholder.get("msg") is None:
            try:
                self._placeholder["msg"] = await self.message.channel.send("📊 描画中…")
                await self._status.reposition()
            except discord.errors.HTTPException:
                self._placeholder["msg"] = None

    async def _hide_placeholder(self) -> None:
        ph = self._placeholder.get("msg")
        if ph is not None:
            try:
                await ph.delete()
            except discord.errors.HTTPException:
                pass
            self._placeholder["msg"] = None

    async def _emit_block(self, seg) -> None:
        """Render a Table/Math segment to an image (immutable, in order).
        Removes the held placeholder first; falls back to text on failure."""
        img_path = None
        try:
            if isinstance(seg, TableSegment):
                img_path = await render_table_image(seg.markdown, caption=seg.caption)
            elif isinstance(seg, MathSegment):
                img_path = await render_math_image(
                    seg.latex, display_mode=seg.display_mode
                )
        except Exception as exc:
            log.warning("[rid=%s] block render failed: %s", get_request_id(), exc)
            img_path = None
        # Drop the placeholder right before placing the final content so the
        # image lands at the same position (a placeholder→image swap, never
        # a raw-markdown→image swap).
        await self._hide_placeholder()
        if img_path:
            self._rendered_images.append(img_path)
            description = None
            if isinstance(seg, MathSegment):
                description = latex_to_discord_text(seg.latex) or seg.latex
                description = description.strip()[:1024] or None
            f = discord.File(img_path, description=description)
            try:
                sent = await self._send_content(file=f)
                if sent is not None:
                    self._rendered_image_message_ids[img_path] = sent.id
                else:
                    self._mark_lost("block image")
            finally:
                f.close()
            return
        # Render failed → raw-text fallback at the same position.
        if isinstance(seg, TableSegment):
            fallback = seg.markdown
        else:
            fallback = (
                f"```\n{seg.latex}\n```" if seg.display_mode else f"`{seg.latex}`"
            )
        for chunk in await asyncio.to_thread(
            self._split_message,
            fallback,
            self.LIVE_DRAFT_LIMIT,
            numbered=False,
        ):
            if await self._send_content(self._disp(chunk)) is None:
                self._mark_lost("block fallback text")

    async def render_incremental(
        self,
        full_text: str,
        *,
        final: bool = False,
        force: bool = False,
        generation: int | None = None,
    ) -> None:
        full_text = full_text or ""
        if self._decoupled and final:
            self._preempt_text()
        async with self._render_lock:
            if generation is not None and (
                generation != self._text_generation or self._final_rendered
            ):
                return  # #151 B9: a commit or the final render superseded it
            now_mono = time.monotonic()
            if (
                not final
                and not force
                and (now_mono - self._acc["last_edit"]) < self.STREAM_EDIT_INTERVAL_S
            ):
                return
            self._acc["last_edit"] = now_mono

            if final:
                settled_end = len(full_text)
                is_open = False
            else:
                # 純 CPU の regex 関数。to_thread の dispatch コストの方が
                # 実行コストより高いので直接呼ぶ（毎 tick 実行される）。
                settled, _pending, is_open = split_settled(
                    full_text,
                    adaptive_math=self._adaptive_math,
                )
                settled_end = len(settled)

            # Emit every closed block in [_emitted, settled_end] in order.
            # Bounded loop: each iteration must advance _emitted (end > 0),
            # but guard against a pathological zero-width span so the event
            # loop can never spin here.
            _guard = 0
            while _guard < 500:
                _guard += 1
                region = full_text[self._emitted["upto"] : settled_end]
                span = first_block_span(
                    region,
                    adaptive_math=self._adaptive_math,
                )
                if span is None:
                    break
                start, end, seg = span
                if end <= 0:
                    break  # never advances → bail (defensive)
                prose_before = region[:start]
                if prose_before.strip():
                    await self._finalize_text(prose_before)
                else:
                    self._draft_msgs.clear()  # freeze any stale draft before block
                await self._emit_block(seg)
                self._emitted["upto"] += end

            # Trailing region after the last emitted block.
            if final:
                tail = full_text[self._emitted["upto"] :]
                if tail.strip():
                    await self._finalize_text(tail)
                await self._hide_placeholder()
                self._final_rendered = True
                return
            if is_open:
                # Prose before the open block (settled) is shown live; the
                # open block is held behind the placeholder until it closes.
                await self._draft_live(full_text[self._emitted["upto"] : settled_end])
                await self._show_placeholder()
            else:
                await self._hide_placeholder()
                await self._draft_live(full_text[self._emitted["upto"] :])

    async def stream_preview(self, partial_turn_text: str) -> None:
        # In-progress text of the CURRENT turn appended to everything
        # already committed. Throttled (the turn-final incremental_send
        # forces a render; the post-stream final flush is authoritative).
        turn_timing.mark("first_text_delta")
        sep = "\n\n" if self._acc["committed"] else ""
        full_text = self._acc["committed"] + sep + (partial_turn_text or "")
        if self._decoupled:
            # #151 B9: hand the latest text to the pump; never await Discord.
            # Whitespace-only text shows nothing, so it is not a render.
            if full_text.strip():
                self._offer("text", (full_text,))
            return
        await self.render_incremental(full_text)

    async def incremental_send(self, text: str) -> None:
        text = (text or "").strip()
        if not text:
            return
        sep = "\n\n" if self._acc["committed"] else ""
        self._acc["committed"] = self._acc["committed"] + sep + text
        log.info(
            "[rid=%s] live commit: +%d chars committed=%d",
            get_request_id(),
            len(text),
            len(self._acc["committed"]),
        )
        if self._decoupled:
            self._preempt_text()
        await self.render_incremental(self._acc["committed"], force=True)
        if self._decoupled:
            self._note_render("text")

    # ── stream-preview pump (#151 B9) ────────────────────────────────────────
    def _offer(self, kind: str, args: tuple) -> None:
        """Store the latest preview of ``kind`` for the pump (latest wins)."""
        if self._pump_closed:
            return
        slot = self._open_slots.get(kind)
        if slot is None:
            slot = {
                "kind": kind,
                "args": args,
                "gen": self._text_generation,
                "dropped": False,
            }
            self._open_slots[kind] = slot
            self._pump_ops.append(slot)
            self._pump_idle.clear()
        else:
            slot["args"] = args
        self._wake_pump()

    def _barrier(self, kind: str, operation) -> None:
        """Queue ``operation`` after every ``kind`` preview offered so far."""
        if self._pump_closed:
            return
        self._open_slots.pop(kind, None)  # later previews queue behind it
        self._pump_ops.append({"kind": "barrier", "for": kind, "run": operation})
        self._pump_idle.clear()
        self._wake_pump()

    def _wake_pump(self) -> None:
        task = self._pump_task
        if task is None or task.done():
            coro = self._pump()
            try:
                self._pump_task = self._track_task(coro, name="live_render_pump")
            except RuntimeError:
                # The runtime is shutting down and refuses new tasks: the turn
                # is being torn down, so the renderer behaves as closed.
                coro.close()
                self._shut_pump_queue()
                return
        self._pump_wake.set()

    def _shut_pump_queue(self) -> None:
        self._pump_closed = True
        for slot in self._open_slots.values():
            slot["dropped"] = True
        self._open_slots.clear()
        self._pump_ops.clear()
        self._pump_idle.set()

    def _preempt_text(self) -> None:
        """A commit or the final render supersedes every queued text preview."""
        self._text_generation += 1
        slot = self._open_slots.pop("text", None)
        if slot is not None:
            slot["dropped"] = True
        self._pump_wake.set()

    def _cadence_delay(self, kind: str) -> float:
        cadence = self._cadence[kind]
        if cadence["renders"] == 0:
            return 0.0  # the first non-empty preview is posted at once
        gap = (
            self.STREAM_FIRST_FOLLOWUP_S
            if cadence["renders"] == 1
            else self.STREAM_EDIT_INTERVAL_S
        )
        return cadence["last"] + gap - time.monotonic()

    def _note_render(self, kind: str) -> None:
        """Start the next cadence window when a render actually finished."""
        now_mono = time.monotonic()
        self._cadence[kind]["renders"] += 1
        self._cadence[kind]["last"] = now_mono
        state = {"text": self._acc, "plan": self._plan_state, "scratch": self._scratch_state}
        state[kind]["last_edit"] = now_mono

    def _remove_op(self, index: int) -> dict:
        op = self._pump_ops[index]
        del self._pump_ops[index]
        if self._open_slots.get(op["kind"]) is op:
            del self._open_slots[op["kind"]]
        return op

    def _absorb(self, op: dict) -> None:
        """Keep a skipped preview's label for the finalize right behind it."""
        if op["kind"] == "plan":
            self._plan_state["kind"] = op["args"][1]
        elif op["kind"] == "scratch":
            self._scratch_state["section"] = op["args"][0]

    def _next_pump_op(self) -> tuple[dict | None, float | None]:
        """The op to run now, else the seconds until a queued slot is due.

        A slot never renders before its cadence window has passed, and a slot
        that is not due never holds up a due slot or a finalize behind it.
        Finalize ops run as soon as they are reached. A not-yet-due preview
        with a finalize of its kind queued behind it is skipped (the finalize
        overwrites that message at once) and only its label is kept.
        """
        wait: float | None = None
        index = 0
        while index < len(self._pump_ops):
            op = self._pump_ops[index]
            kind = op["kind"]
            if kind == "barrier":
                return self._remove_op(index), None
            if op["dropped"] or (kind == "text" and op["gen"] != self._text_generation):
                self._remove_op(index)
                continue
            delay = self._cadence_delay(kind)
            if delay <= 0:
                return self._remove_op(index), None
            if any(
                later["kind"] == "barrier" and later["for"] == kind
                for later in list(self._pump_ops)[index + 1 :]
            ):
                self._absorb(self._remove_op(index))
                continue
            wait = delay if wait is None else min(wait, delay)
            index += 1
        return None, wait

    async def _pump(self) -> None:
        while True:
            op, delay = self._next_pump_op()
            if op is None:
                if not self._pump_ops:
                    self._pump_idle.set()
                    if self._pump_closed:
                        return
                # Sleep until the earliest slot is due; a newer value, a
                # finalize, a pre-emption or aclose wakes it early.
                self._pump_wake.clear()
                if delay is None:
                    await self._pump_wake.wait()
                else:
                    try:
                        await asyncio.wait_for(self._pump_wake.wait(), delay)
                    except TimeoutError:
                        pass
                continue
            kind = op["kind"]
            try:
                if kind == "barrier":
                    await op["run"]()
                else:
                    await self._render_slot(op)
            except Exception as exc:
                log.warning(
                    "[rid=%s] live %s render failed: %s", get_request_id(), kind, exc
                )

    async def _render_slot(self, op: dict) -> None:
        kind = op["kind"]
        try:
            if kind == "text":
                await self.render_incremental(
                    op["args"][0], force=True, generation=op["gen"]
                )
            elif kind == "plan":
                await self._plan_preview_now(*op["args"])
            else:
                await self._scratch_preview_now(*op["args"])
        finally:
            # Also after a failed render, so a failing call is not retried in
            # a tight loop. A text preview superseded by a commit or the final
            # render did not render and starts no window.
            if kind != "text" or (
                op["gen"] == self._text_generation and not self._final_rendered
            ):
                self._note_render(kind)

    async def settle_stream(self) -> None:
        """The model call is over: drop every queued preview (text, plan and
        scratch), then wait for queued finalize ops and an in-flight render
        (bounded by PUMP_CLOSE_WAIT_S), so none lands after the publish
        decision."""
        if not self._decoupled:
            return
        self._preempt_text()
        for slot in self._open_slots.values():
            slot["dropped"] = True
        self._open_slots.clear()
        self._pump_wake.set()
        try:
            await asyncio.wait_for(self._pump_idle.wait(), self.PUMP_CLOSE_WAIT_S)
        except TimeoutError:
            log.warning(
                "[rid=%s] live render still in flight at publish", get_request_id()
            )
        async with self._render_lock:
            pass

    async def aclose(self) -> None:
        """Stop the pump (idempotent). Queued previews are dropped; queued
        finalize ops still run and an in-flight render finishes (so a posted
        draft is registered), bounded by PUMP_CLOSE_WAIT_S, then the task is
        cancelled. A content post already on its way to Discord is not
        cancelled with it: it completes in its own task and is recorded when
        it lands."""
        self._pump_closed = True
        for slot in self._open_slots.values():
            slot["dropped"] = True
        self._open_slots.clear()
        task = self._pump_task
        if task is None or task.done():
            return
        self._pump_wake.set()
        try:
            done, _pending = await asyncio.wait({task}, timeout=self.PUMP_CLOSE_WAIT_S)
        except asyncio.CancelledError:
            task.cancel()
            raise
        if not done:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._pump_ops.clear()
        self._pump_idle.set()

    # ── parallel tool-call notice ────────────────────────────────────────────
    async def flush_tool_notice(self) -> None:
        lines = self._tool_notice_state.get("lines") or []
        if not lines:
            return
        self._tool_notice_state["lines"] = []
        shown = lines[: self.TOOL_NOTICE_MAX_LINES]
        extra = len(lines) - len(shown)
        payload = "\n".join(shown)
        if extra > 0:
            payload += f"\n-# …他 {extra} 件"
        if len(payload) > 1990:
            payload = payload[:1960] + "\n…(truncated)"
        try:
            await self._send_or_edit_live(
                self._tool_notice_state, payload, label="tool notice"
            )
        except Exception as exc:
            log.warning("tool notice send/edit failed: %s", exc)

    async def _send_or_edit_live(self, state: dict, payload: str, *, label: str) -> None:
        """Send ``state["msg"]`` the first time, edit it afterwards; a deleted
        message is re-posted at the bottom (edit_or_repost, #125)."""
        existing = state.get("msg")
        if existing is None:
            state["msg"] = await self.message.channel.send(payload)
            await self._status.reposition()
            return
        await self._edit_live(state, payload, label=label)

    async def _edit_live(self, state: dict, payload: str, *, label: str) -> None:
        existing = state["msg"]
        result = await edit_or_repost(
            existing,
            channel=self.message.channel,
            budget=self._reposts,
            label=label,
            content=payload,
        )
        if result is not None and result is not existing:
            state["msg"] = result
            await self._status.reposition()

    async def tool_invocation_send(self, tool_name: str, tool_input: dict) -> None:
        self._job.phase = JobPhase.TOOL_RUNNING
        try:
            from services.claude_api.status import tool_oneline

            line = tool_oneline(tool_name, tool_input)
        except Exception as exc:
            log.warning("tool notice format failed: %s", exc)
            return
        if not line:
            return
        self._tool_notice_state["lines"].append(line)
        # Debounce: collapse a burst of parallel tool calls into one edit by
        # (re)scheduling the flush TOOL_BATCH_WINDOW_S after the latest call.
        pending = self._tool_notice_state.get("task")
        if pending and not pending.done():
            pending.cancel()

        async def _delayed_flush():
            try:
                await asyncio.sleep(self.TOOL_BATCH_WINDOW_S)
            except asyncio.CancelledError:
                return
            await self.flush_tool_notice()

        self._tool_notice_state["task"] = self._track_task(
            _delayed_flush(), name="tool_notice_flush"
        )

    # ── Scratchpad live preview ──────────────────────────────────────────────
    async def scratch_stream_preview(self, section: str, content: str, op: str) -> None:
        """Live-render an in-progress Scratchpad write so the channel isn't
        silent while the model works out its scratch notes (tool_loop.py
        forwards ``input_json`` stream events here). Throttled the same as
        prose streaming; a single message is edited in place per turn."""
        if self._decoupled:
            self._offer("scratch", (section, content, op))  # #151 B9
            return
        now_mono = time.monotonic()
        if (now_mono - self._scratch_state["last_edit"]) < self.STREAM_EDIT_INTERVAL_S:
            return
        self._scratch_state["last_edit"] = now_mono
        await self._scratch_preview_now(section, content, op)

    async def _scratch_preview_now(self, section: str, content: str, op: str) -> None:
        self._scratch_state["section"] = section
        tail = (content or "")[-self.SCRATCH_PREVIEW_TAIL_CHARS :]
        quoted = "\n".join(f"> {line}" for line in tail.splitlines()) or "> …"
        payload = self._disp(f"-# 💭 メモ「{section}」を記述中…\n{quoted}")
        try:
            await self._send_or_edit_live(
                self._scratch_state, payload, label="scratch preview"
            )
        except Exception as exc:
            log.warning("scratch preview send/edit failed: %s", exc)

    async def scratch_finalize(self) -> None:
        """Collapse the live Scratchpad draft into a 1-line subtext summary
        once its content_block closes, so the finished write doesn't leave a
        multi-line quote block cluttering the channel."""
        if self._decoupled:
            self._barrier("scratch", self._scratch_finalize_now)  # #151 B9
            return
        await self._scratch_finalize_now()

    async def _scratch_finalize_now(self) -> None:
        section = self._scratch_state.get("section")
        existing = self._scratch_state.get("msg")
        if section is None or existing is None:
            return
        self._scratch_state["summary"].append(section)
        lines = [f"-# 💭 メモ「{s}」" for s in self._scratch_state["summary"]]
        payload = "\n".join(lines)
        try:
            await self._edit_live(
                self._scratch_state, payload, label="scratch preview collapse"
            )
        except Exception as exc:
            log.warning("scratch preview collapse failed: %s", exc)
        self._scratch_state["section"] = None

    # ── Plan / Verify live preview ───────────────────────────────────────────
    async def plan_stream_preview(self, text: str, kind: str) -> None:
        """Live-render the model's in-progress thinking (kind="計画") or the
        verifier's narration (kind="検証") so the channel isn't silent during
        deliberate planning/verification. Throttled the same as scratch; a
        single message is edited in place. Raw reasoning shows live, then
        ``plan_finalize`` collapses it into a capped 1-line subtext summary."""
        turn_timing.mark("first_thinking_delta" if kind == "計画" else "first_verify_delta")
        if self._decoupled:
            self._offer("plan", (text, kind))  # #151 B9
            return
        now_mono = time.monotonic()
        if (now_mono - self._plan_state["last_edit"]) < self.STREAM_EDIT_INTERVAL_S:
            return
        self._plan_state["last_edit"] = now_mono
        await self._plan_preview_now(text, kind)

    async def _plan_preview_now(self, text: str, kind: str) -> None:
        self._plan_state["kind"] = kind
        emoji = "🔎" if kind == "検証" else "🧠"
        tail = (text or "")[-self.SCRATCH_PREVIEW_TAIL_CHARS :]
        quoted = "\n".join(f"> {line}" for line in tail.splitlines()) or "> …"
        payload = self._disp(f"-# {emoji} {kind}中…\n{quoted}")
        try:
            await self._send_or_edit_live(
                self._plan_state, payload, label="plan preview"
            )
        except Exception as exc:
            log.warning("plan preview send/edit failed: %s", exc)

    async def plan_finalize(self) -> None:
        """Collapse the live plan/verify draft into capped 1-line subtext
        summaries once its content_block closes, so raw reasoning doesn't stay
        in the channel. Repeated blocks of the same kind fold into ``×N``."""
        if self._decoupled:
            self._barrier("plan", self._plan_finalize_now)  # #151 B9
            return
        await self._plan_finalize_now()

    async def _plan_finalize_now(self) -> None:
        kind = self._plan_state.get("kind")
        existing = self._plan_state.get("msg")
        if kind is None or existing is None:
            return
        self._plan_state["summary"].append(kind)
        kinds = self._plan_state["summary"]
        lines = []
        for k in ("計画", "検証"):
            n = kinds.count(k)
            if n:
                emoji = "🔎" if k == "検証" else "🧠"
                suffix = f" ×{n}" if n > 1 else ""
                lines.append(f"-# {emoji} {k}{suffix}")
        payload = "\n".join(lines) or f"-# 🧠 {kind}"
        try:
            await self._edit_live(
                self._plan_state, payload, label="plan preview collapse"
            )
        except Exception as exc:
            log.warning("plan preview collapse failed: %s", exc)
        self._plan_state["kind"] = None
