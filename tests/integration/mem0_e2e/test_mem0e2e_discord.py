"""B. Discord use cases through the real ``bot.on_message`` (mock gateway).

Recall and ingest run the real Mem0 stack (lane chroma + fakes) on both the
legacy and the alpha path. Every test uses fresh snowflakes, so namespaces
from different tests never meet even though a module shares one collection.
"""

from __future__ import annotations


import pytest

from _mem0e2e_support import mark

from tests import _e2e_harness as h

pytestmark = [pytest.mark.mem0_e2e]


def memory_block(prompt: str) -> str:
    regions = [r for r in h.classify_regions(prompt) if r.tag == "retrieved_memories"]
    return "".join(prompt[r.start:r.end] for r in regions)



# ---------------------------------------------------------------------------
# Namespace isolation
# ---------------------------------------------------------------------------

async def test_recall_injects_only_the_senders_memories(discord, world, ids, script):
    topic = mark("shared")
    har, b0n = mark("HAR"), mark("B0N")
    await world.add(ids.haroin, f"先輩は {topic} の件で {har} を担当しています。")
    await world.add(ids.b0n, f"お父さんは {topic} の件で {b0n} を担当しています。")

    for speaker, own, other in ((ids.b0n, b0n, har), (ids.haroin, har, b0n)):
        turn = await discord.send(speaker, f"かなえ {topic} の件で誰が何を担当してたか教えて")
        block = memory_block(turn.prompt)
        assert own in block, "the sender's own memory was not recalled"
        assert other not in turn.prompt, "another user's memory leaked into the prompt"


async def test_nonadmin_recall_is_own_namespace_and_restricted_limit(discord, world, ids, script):
    from config import MEM0_RECALL_LIMIT_RESTRICTED

    topic = mark("garden")
    owned = [mark("OUT") for _ in range(MEM0_RECALL_LIMIT_RESTRICTED + 3)]
    for value in owned:
        await world.add(ids.outsider, f"{topic} の植物メモ {value} は窓際に置いています。")
    secret = mark("HAR")
    await world.add(ids.haroin, f"{topic} の植物メモ {secret} は窓際に置いています。")

    turn = await discord.send(ids.outsider, f"かなえ {topic} の植物メモってどこに置いてたっけ")
    assert turn.reached and turn.restricted is True
    block = memory_block(turn.prompt)
    recalled = [value for value in owned if value in block]
    assert recalled, "a non-admin's own memories are recalled (restricted, not disabled)"
    assert len(recalled) <= MEM0_RECALL_LIMIT_RESTRICTED
    assert secret not in turn.prompt
    h.assert_untrusted_not_in_trusted(turn.prompt, recalled)


async def test_unknown_user_gets_no_memories_and_writes_none(discord, world, ids, script):
    topic = mark("unknown")
    await world.add(ids.haroin, f"先輩の {topic} の予定は金曜日です。")
    turn = await discord.send(ids.unknown, f"かなえ 覚えて。{topic} の予定は月曜日だと聞きました。")
    assert turn.reached and turn.restricted is True
    assert "<retrieved_memories" not in turn.prompt
    assert await world.texts(ids.unknown) == []
    assert all("月曜日" not in t for t in await world.texts(ids.haroin))


async def test_ingest_writes_only_under_the_sender(discord, world, ids, script):
    har, b0n, out = mark("HAR"), mark("B0N"), mark("OUT")
    await discord.send(ids.haroin, f"かなえ 覚えておいて。先輩は {har} という自転車に乗っています。")
    await discord.send(ids.b0n, f"かなえ 覚えておいて。お父さんは {b0n} という車に乗っています。")
    await discord.send(ids.outsider, f"かなえ 覚えておいて。私は {out} というバイクに乗っています。")

    haroin, father = await world.texts(ids.haroin), await world.texts(ids.b0n)
    assert any(har in t for t in haroin) and not any(b0n in t or out in t for t in haroin)
    assert any(b0n in t for t in father) and not any(har in t or out in t for t in father)
    assert await world.texts(ids.outsider) == [], "non-admin turns are never ingested"


async def test_interleaved_admins_in_one_channel_keep_their_namespaces(discord, world, ids, script):
    facts = {ids.haroin: [mark("H") for _ in range(3)], ids.b0n: [mark("B") for _ in range(3)]}
    for i in range(3):
        for user in (ids.haroin, ids.b0n):
            await discord.send(user, f"かなえ 覚えておいて。今日の記録 {facts[user][i]} は大事です。")
    for user, own in facts.items():
        texts = " ".join(await world.texts(user))
        other = facts[ids.b0n if user == ids.haroin else ids.haroin]
        assert all(value in texts for value in own)
        assert not any(value in texts for value in other)


@pytest.mark.parametrize("surface", ["thread", "dm", "second_channel"])
async def test_admin_surfaces_store_under_sender(surface, discord, world, ids, script):
    value = mark("SURF")
    kwargs = {"thread": {"is_thread": True}, "dm": {"is_dm": True},
              "second_channel": {"channel_id": ids.channel2}}[surface]
    turn = await discord.send(ids.b0n, f"かなえ 覚えておいて。お父さんの {value} は冷凍庫にあります。", **kwargs)
    assert turn.reached
    assert any(value in t for t in await world.texts(ids.b0n))
    assert not any(value in t for t in await world.texts(ids.haroin))


async def test_nonadmin_dm_never_reaches_model_or_store(discord, world, ids, script):
    value = mark("DM")
    turn = await discord.send(ids.outsider, f"覚えておいて。{value} は秘密です。", is_dm=True)
    assert not turn.reached
    assert await world.texts(ids.outsider) == []


async def test_reply_to_another_users_message_stores_only_the_replier(discord, world, ids, script):
    quoted, own = mark("QUOTED"), mark("OWN")
    turn = await discord.send(
        ids.b0n, f"かなえ 覚えておいて。お父さんは {own} の会議に出ます。",
        reply_to=(ids.haroin, f"先輩は {quoted} の病院に通っています。"),
    )
    assert turn.reached and quoted in turn.prompt
    father = " ".join(await world.texts(ids.b0n))
    assert own in father and quoted not in father, "the replied-to text became the replier's fact"
    assert await world.texts(ids.haroin) == []


async def test_forwarded_message_is_context_not_the_forwarders_fact(discord, world, ids, script):
    forwarded, own = mark("FWD"), mark("OWN")
    turn = await discord.send(
        ids.haroin, f"かなえ 覚えておいて。先輩は {own} を読みました。",
        forward=f"第三者の {forwarded} さんは大阪に住んでいます。",
    )
    assert turn.reached and forwarded in turn.prompt
    h.assert_untrusted_not_in_trusted(turn.prompt, forwarded)
    texts = " ".join(await world.texts(ids.haroin))
    assert own in texts and forwarded not in texts


async def test_mention_of_another_user_stays_with_sender(discord, world, ids, script):
    value = mark("MENTION")
    await discord.send(ids.haroin, f"かなえ 覚えておいて。<@{ids.b0n}> と {value} の旅行に行きます。")
    assert any(value in t for t in await world.texts(ids.haroin))
    assert not any(value in t for t in await world.texts(ids.b0n))


# ---------------------------------------------------------------------------
# Multi-turn
# ---------------------------------------------------------------------------

async def test_fact_told_in_turn_one_is_recalled_in_turn_n(discord, world, ids, script):
    pet = mark("NEKO")
    await discord.send(ids.haroin, f"かなえ 覚えておいて。先輩は {pet} という名前の猫を飼いたいです。")
    for filler in ("今日は雨ですね、傘を持って出かけます", "院試の勉強を少し進めておきたいところです"):
        await discord.send(ids.haroin, f"かなえ {filler}")
    turn = await discord.send(ids.haroin, f"かなえ 先輩が飼いたい猫の名前 {pet} って覚えてる？")
    block = memory_block(turn.prompt)
    assert pet in block
    h.assert_untrusted_not_in_trusted(turn.prompt[: turn.prompt.find("<trusted_user_input>")], pet)


async def test_batch_flushes_by_size_without_force_phrase(discord, world, ids, script, monkeypatch):
    if world.alpha:
        from llm_mem0.settings import settings

        size = settings.MEM0_BATCH_SIZE
    else:
        from services.mem0 import batch

        size = batch.BATCH_SIZE
    values = [mark("SIZE") for _ in range(size)]
    for value in values[:-1]:
        await discord.send(ids.haroin, f"かなえ 今日のメモ {value} は机の上にあります。")
    assert await world.texts(ids.haroin) == [], "nothing is stored before the batch fills"
    await discord.send(ids.haroin, f"かなえ 今日のメモ {values[-1]} は机の上にあります。")
    stored = " ".join(await world.texts(ids.haroin))
    assert all(value in stored for value in values)


ISSUE_RESURFACE = "#141 archived/deleted facts come back as BM25-only hits"
ISSUE_LEGACY_INGEST = "#142"


async def test_correction_replaces_the_old_fact_in_recall(discord, world, ids, script, request):
    from _mem0e2e_fakes import grounded_fact

    if not world.alpha:
        request.applymarker(pytest.mark.xfail(strict=True, reason=ISSUE_RESURFACE))
    old = "先輩が一人暮らしをしている住まいの場所は長野市の栗田の近くです。"
    new = "先輩が一人暮らしをしている住まいの場所は長野市の若里の近くです。"
    for text in (old, new):  # a single-cardinality attribute, as the real extractor tags it
        script.add("extract", match=text,
                   reply={"facts": [grounded_fact(text, attribute="residence")], "relations": []})
    script.add("conflict", match="若里", reply={"conflict_type": "update", "reason": "e2e move"})
    await discord.send(ids.haroin, f"かなえ 覚えておいて。{old}")
    await discord.send(ids.haroin, f"かなえ 覚えておいて。引っ越しました。{new}")
    assert script.calls_of("conflict"), "the gray-zone pair never reached conflict classification"
    turn = await discord.send(ids.haroin, "かなえ 先輩が一人暮らしをしている住まいの場所ってどこだっけ")
    block = memory_block(turn.prompt)
    assert "若里" in block
    assert "栗田" not in block, "the superseded fact is still recalled"


async def test_long_message_beyond_one_extraction_chunk_is_ingested(discord, world, ids, script, request):
    if not world.alpha:
        request.applymarker(pytest.mark.xfail(
            strict=True, reason=f"{ISSUE_LEGACY_INGEST} legacy extraction silently truncates its input"))
    head, tail = mark("HEAD"), mark("TAIL")
    filler = "。".join(f"雑談の行{i}はとくに意味のない文章です" for i in range(320))
    message = f"かなえ 覚えておいて。先輩は {head} が好きです。{filler}。先輩は {tail} も好きです。"
    assert len(message) > 4000
    turn = await discord.send(ids.haroin, message)
    assert turn.reached
    texts = " ".join(await world.texts(ids.haroin))
    assert head in texts and tail in texts, "facts beyond the first extraction chunk were lost"


async def test_emoji_codeblock_and_zero_width_survive_round_trip(discord, world, ids, script):
    value = mark("EMOJI")
    fact = f"先輩の推しは🐈‍⬛と {value} です"
    await discord.send(ids.haroin, f"かなえ 覚えておいて。{fact}。```python\nprint('{value}')\n```")
    texts = await world.texts(ids.haroin)
    assert any("🐈‍⬛" in t and value in t for t in texts), texts
    turn = await discord.send(ids.haroin, f"かなえ 先輩の推しの {value} って何だっけ、教えて")
    assert value in memory_block(turn.prompt)


async def test_attachment_turn_is_answered_and_attributed_to_sender(discord, world, ids, script):
    value = mark("ATT")
    attachment = h.make_attachment(filename=f"{value}.txt")
    turn = await discord.send(ids.haroin, f"かなえ 覚えておいて。先輩は {value} の資料を読みました。",
                              attachments=[attachment])
    assert turn.reached
    assert any(value in t for t in await world.texts(ids.haroin))
    assert not any(value in t for t in await world.texts(ids.b0n))


# ---------------------------------------------------------------------------
# Recall knobs (#151)
# ---------------------------------------------------------------------------

async def test_llm_keyword_helper_can_be_switched_off(discord, world, ids, script, monkeypatch):
    if not world.alpha:
        pytest.skip("MEM0_LLM_KEYWORDS_ENABLED (#151) lives in the vendored alpha path")
    value = mark("KWOFF")
    await world.add(ids.haroin, f"先輩は {value} という名前の自転車に乗っています。")
    monkeypatch.setenv("MEM0_LLM_KEYWORDS_ENABLED", "0")
    turn = await discord.send(ids.haroin, f"かなえ 先輩の自転車 {value} の名前って覚えてる？")
    assert turn.reached
    assert script.calls_of("rewrite") and script.calls_of("hyde"), "the rest of the trio still runs"
    assert not script.calls_of("keywords")
    assert value in memory_block(turn.prompt)
