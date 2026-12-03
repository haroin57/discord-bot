"""Provider-native planning for the deliberate tier."""
from __future__ import annotations
import logging

from services.codex_app_server.session import _invoke

log = logging.getLogger(__name__)


async def run(*, prompt, user_request: str, model: str, channel_id: int, execute,
              route_judgment: bool, status_callback=None,
              scratch_stream_callback=None, scratch_finalize_callback=None):
    from config import DELIB_PLANNER_ENABLED
    from services.claude_api.planner import generate_plan, render_plan_block

    def prepend(text, original):
        return text + '\n\n' + original if isinstance(original, str) else [{'type':'text','text':text}, *original]

    if DELIB_PLANNER_ENABLED:
        await _invoke(status_callback, '計画を作成しています。')
        plan = await generate_plan(user_request=user_request, model=model, channel_id=channel_id)
        if plan is not None and not plan.trivial:
            block = render_plan_block(plan, scratchpad_available=True)
            prompt = prepend(block, prompt)
            await _invoke(scratch_stream_callback, '計画', block, 'write')
            await _invoke(scratch_finalize_callback)
    # MAGI-lite and the independent verifier were removed (#111): the draft is sent as-is.
    return await execute(prompt)
