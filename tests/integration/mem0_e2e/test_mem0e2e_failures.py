"""B. Failure modes: the turn always answers, and Mem0 state stays honest.

Recall hangs / store exceptions / provider 429 / poison batches, on both
paths. "Answers" means the turn reached the (mocked) model call; "honest"
means a failed ingest is retained or dead-lettered, never silently acked.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from _mem0e2e_support import mark

pytestmark = [pytest.mark.mem0_e2e]



def batch_files(state_dir: str, sub: str) -> list[Path]:
    return sorted((Path(state_dir) / sub).glob("*")) if (Path(state_dir) / sub).exists() else []


# The fake 429 carries ``retry-after: 1`` (_mem0e2e_fakes). Since #115 / ADR-0064
# a rate-limited batch is not re-offered before that, whatever backoff the
# caller asks for, so a recovery that should make progress waits it out first.
RETRY_AFTER_S = 1.0


async def recover(world, user_id: int, *, times: int = 1, after_retry_after: bool = False) -> None:
    import bot_record
    from config import STATE_DIR

    for _ in range(times):
        if after_retry_after:
            await asyncio.sleep(RETRY_AFTER_S + 0.2)
        await bot_record.recover_alpha_batches_once(
            add_memories=world.mem0.add_memories, allowed_user_ids=[str(user_id)],
            state_dir=STATE_DIR, max_age_seconds=0, max_batches=10,
            retry_base_seconds=0, retry_max_seconds=0,
        )


async def test_hung_recall_times_out_and_the_turn_still_answers(discord, world, ids, script, monkeypatch):
    import config

    value = mark("HANG")
    await world.add(ids.haroin, f"先輩は {value} の資料を持っています。")
    monkeypatch.setattr(config, "MEM0_RECALL_TIMEOUT_S", 0.5)
    script.add("rewrite", error="hang")
    turn = await discord.send(ids.haroin, f"かなえ {value} の資料って誰が持ってたっけ、確認したい")
    assert turn.reached
    assert "<retrieved_memories" not in turn.prompt


async def test_hung_recall_helper_fails_open_within_its_budget(discord, world, ids, script, monkeypatch):
    if not world.alpha:
        pytest.skip("the per-helper recall budget (#151) lives in the vendored alpha path")
    import config

    value = mark("BUDGET")
    await world.add(ids.haroin, f"先輩は {value} の資料を持っています。")
    # Shorter than the inherited 10 s helper timeout of the e2e env: without
    # the recall budget the whole recall would be cancelled here.
    monkeypatch.setattr(config, "MEM0_RECALL_TIMEOUT_S", 5.0)
    monkeypatch.setenv("MEM0_RECALL_HELPER_TIMEOUT_S", "0.3")
    script.add("rewrite", error="hang")
    turn = await discord.send(ids.haroin, f"かなえ {value} の資料って誰が持ってたっけ、確認したい")
    assert turn.reached
    assert script.calls_of("rewrite"), "the hung helper was never asked"
    start = turn.prompt.find("<retrieved_memories")
    assert start >= 0, "the recall was lost instead of failing open"
    assert value in turn.prompt[start:turn.prompt.find("</retrieved_memories>", start)]


@pytest.mark.parametrize("operation", ["query", "get"])
async def test_store_exception_during_recall_does_not_break_the_turn(
        operation, discord, world, ids, script, monkeypatch):
    value = mark("EXC")
    await world.add(ids.haroin, f"先輩は {value} の予約をしています。")
    mem = world.mem0.client._get_mem0()

    def broken(*args, **kwargs):
        raise ConnectionError("chroma unreachable (e2e)")

    with pytest.MonkeyPatch.context() as outage:
        outage.setattr(mem.vector_store.collection, operation, broken)
        turn = await discord.send(ids.haroin, f"かなえ {value} の予約ってどうなってたか教えて")
    assert turn.reached
    after = await discord.send(ids.haroin, f"かなえ {value} の予約ってどうなってたか教えて")
    assert value in after.prompt, "recall did not recover once the store came back"


async def test_store_exception_during_ingest_keeps_the_batch(discord, world, ids, script, monkeypatch):
    value = mark("ADDFAIL")
    mem = world.mem0.client._get_mem0()

    def broken(*args, **kwargs):
        raise ConnectionError("chroma unreachable (e2e)")

    with pytest.MonkeyPatch.context() as outage:
        outage.setattr(mem.vector_store.collection, "add", broken)
        turn = await discord.send(ids.haroin, f"かなえ 覚えておいて。先輩は {value} を予約しました。")
    assert turn.reached
    assert not any(value in t for t in await world.texts(ids.haroin))
    if not world.alpha:
        pytest.skip("legacy batch ingest has no retry/ack contract (fire-and-forget)")
    await recover(world, ids.haroin)
    assert any(value in t for t in await world.texts(ids.haroin)), "failed batch was not retried"


async def test_one_429_defers_the_batch_until_retry_after(discord, world, ids, script):
    if not world.alpha:
        pytest.skip("legacy extraction has no retry contract")
    from config import STATE_DIR

    value = mark("RATE")
    rule = script.add("extract", error="429", times=1)
    turn = await discord.send(ids.haroin, f"かなえ 覚えておいて。先輩は {value} に行きます。")
    assert turn.reached
    # ADR-0064: a 429 is not re-asked inside the same extraction (that only
    # burns quota); the batch is kept and offered again after Retry-After.
    assert rule.used == 1
    assert not any(value in t for t in await world.texts(ids.haroin))
    assert not batch_files(STATE_DIR, "mem0_batch_deadletter")
    await recover(world, ids.haroin)
    assert not any(value in t for t in await world.texts(ids.haroin)), "re-offered before Retry-After"
    await recover(world, ids.haroin, after_retry_after=True)
    assert any(value in t for t in await world.texts(ids.haroin))


async def test_429_for_a_whole_drain_is_retried_not_lost(discord, world, ids, script):
    value = mark("RATE")
    # The turn's own drain and the first recovery are both rate limited (one
    # extraction call each: a 429 ends the attempt loop, ADR-0064).
    script.add("extract", error="429", times=2)
    turn = await discord.send(ids.haroin, f"かなえ 覚えておいて。先輩は {value} に行きます。")
    assert turn.reached
    if not world.alpha:
        assert not any(value in t for t in await world.texts(ids.haroin))
        pytest.skip("legacy fails open on 429: the batch is dropped (no retry contract)")
    from config import STATE_DIR

    assert not any(value in t for t in await world.texts(ids.haroin))
    assert not batch_files(STATE_DIR, "mem0_batch_deadletter")
    await recover(world, ids.haroin, after_retry_after=True)
    assert not any(value in t for t in await world.texts(ids.haroin))
    assert not batch_files(STATE_DIR, "mem0_batch_deadletter")
    await recover(world, ids.haroin, after_retry_after=True)
    assert any(value in t for t in await world.texts(ids.haroin))


async def test_sustained_429_never_deadletters_a_healthy_batch(discord, world, ids, script):
    """Regression test for #115: 429 used to be swallowed into '' ->
    truncated_extraction (deterministic) and dead-lettered after 5 tries."""
    if not world.alpha:
        pytest.skip("alpha batch contract only")
    from config import MEM0_BATCH_MAX_DETERMINISTIC_FAILURES, STATE_DIR

    value = mark("RATE")
    outage = script.add("extract", error="429")
    await discord.send(ids.haroin, f"かなえ 覚えておいて。先輩は {value} に行きます。")
    await recover(world, ids.haroin, times=MEM0_BATCH_MAX_DETERMINISTIC_FAILURES, after_retry_after=True)
    assert outage.used == 1 + MEM0_BATCH_MAX_DETERMINISTIC_FAILURES, "a recovery did not reach the provider"
    script.rules.remove(outage)
    assert not batch_files(STATE_DIR, "mem0_batch_deadletter"), "a rate-limited batch was dead-lettered"
    await recover(world, ids.haroin, after_retry_after=True)
    assert any(value in t for t in await world.texts(ids.haroin))


async def test_poison_batch_is_deadlettered_and_does_not_block_the_channel(discord, world, ids, script):
    if not world.alpha:
        pytest.skip("alpha batch contract only (ADR-0057)")
    from config import MEM0_BATCH_MAX_DETERMINISTIC_FAILURES, STATE_DIR

    poison, later = mark("POISON"), mark("LATER")
    script.add("extract", match=poison, reply={"facts": "not-a-list"})
    turn = await discord.send(ids.haroin, f"かなえ 覚えておいて。先輩は {poison} です。")
    assert turn.reached
    await recover(world, ids.haroin, times=MEM0_BATCH_MAX_DETERMINISTIC_FAILURES)
    dead = batch_files(STATE_DIR, "mem0_batch_deadletter")
    assert dead, "poison batch was never dead-lettered"
    lines = [json.loads(line) for path in dead for line in path.read_text().splitlines()]
    assert any(poison in json.dumps(line, ensure_ascii=False) for line in lines)
    await discord.send(ids.haroin, f"かなえ 覚えておいて。先輩は {later} が好きです。")
    texts = " ".join(await world.texts(ids.haroin))
    assert later in texts and poison not in texts


async def test_provider_exception_keeps_turn_answering(discord, world, ids, script):
    value = mark("BOOM")
    script.add("*", error="exception")
    turn = await discord.send(ids.haroin, f"かなえ 覚えておいて。先輩は {value} を買いました。")
    assert turn.reached
    assert not any(value in t for t in await world.texts(ids.haroin))
