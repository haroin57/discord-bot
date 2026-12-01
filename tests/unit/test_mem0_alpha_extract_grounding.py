"""Issue #103: ungrounded extraction items are dropped, never stored, and no
longer fail the whole chunk; schema-broken output still fails."""
import json
import os
import re
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

alpha_only = pytest.mark.skipif(os.environ.get("MEM0_ALPHA_ENABLED") != "1",
                                reason="alpha-only lane")

USER_TEXT = "夏花葬送っていう同人の小説がもとになってて、その内容をかなり反映していると思う"
QUOTE = "夏花葬送っていう同人の小説がもとになってて"


def fact(text, **kwargs):
    return {"speaker": "self", "text": text, "importance": 3, "category": "hobby",
            "scope": "global", **kwargs}


def test_output_template_requires_source_quote_for_facts_and_relations():
    from llm_mem0 import extract
    template = next(line for line in extract._EXTRACT_PROMPT.splitlines()
                    if line.startswith('{{"facts":'))
    facts_part, relations_part = template.split('"relations":', 1)
    assert '"source_quote":"<user_text の連続した原文>"' in facts_part
    assert '"source_quote":"<user_text の連続した原文>"' in relations_part
    # The rule text the template now matches is kept.
    assert "各 fact と relation に source_quote を付け" in extract._EXTRACT_PROMPT
    # The template must survive str.format (doubled braces only).
    rendered = extract._EXTRACT_PROMPT.format(
        context_hint="", user_text="", assistant_text="", known_entities="",
        alias_resolution="")
    assert re.search(r'"source_quote":"<user_text の連続した原文>"\}\],"relations"', rendered)


@pytest.fixture(scope="module", autouse=True)
def alpha_bootstrap():
    if os.environ.get("MEM0_ALPHA_ENABLED") == "1":
        import services.mem0 as package
        return package
    return None


@pytest.fixture
def extract(monkeypatch):
    from llm_mem0 import extract
    monkeypatch.setenv("MEM0_EXTRACT_MAX_ATTEMPTS", "2")
    monkeypatch.setattr(extract, "_format_known_entities", lambda *_: "")
    return extract


def backend(monkeypatch, extract, payloads):
    b = NS(complete=AsyncMock(side_effect=[
        json.dumps(p, ensure_ascii=False) if isinstance(p, dict) else p for p in payloads]))
    monkeypatch.setattr(extract, "get_auth_backend", lambda: b)
    return b


@alpha_only
@pytest.mark.asyncio
async def test_quote_less_paraphrase_is_dropped_with_ok_status(extract, monkeypatch, caplog):
    paraphrase = {"facts": [fact("同人小説『夏花葬送』が原作の作品を知っている")]}
    b = backend(monkeypatch, extract, [paraphrase, paraphrase])
    with caplog.at_level("WARNING", logger=extract.log.name):
        result = await extract.extract_full_signals(USER_TEXT, "")
    assert b.complete.await_count == 2  # the retry on rejected output is kept
    assert result["status"] == "ok" and result["facts"] == [] and result["rejected"] == 1
    assert "error" not in result
    assert any("dropped 1 ungrounded" in r.getMessage() for r in caplog.records)


@alpha_only
@pytest.mark.asyncio
async def test_grounded_sibling_survives_and_carries_quote(extract, monkeypatch):
    payload = {"facts": [fact("夏花葬送という同人小説を知っている", source_quote=QUOTE),
                         fact("言い換えだけの fact")],
               "relations": [{"src": "ユーザー", "rel_type": "knows", "dst": "夏花葬送",
                              "source_quote": QUOTE},
                             {"src": "ユーザー", "rel_type": "loves", "dst": "夏花葬送"}]}
    backend(monkeypatch, extract, [payload, payload])
    result = await extract.extract_full_signals(USER_TEXT, "")
    assert result["status"] == "ok" and result["rejected"] == 1
    assert [(f["text"], f["source_quote"]) for f in result["facts"]] == [
        ("夏花葬送という同人小説を知っている", QUOTE)]
    assert [r["rel_type"] for r in result["relations"]] == ["knows"]


@alpha_only
@pytest.mark.asyncio
async def test_retry_still_recovers_grounded_output(extract, monkeypatch):
    b = backend(monkeypatch, extract, [
        {"facts": [fact("言い換え")]},
        {"facts": [fact("夏花葬送という同人小説を知っている", source_quote=QUOTE)]}])
    result = await extract.extract_full_signals(USER_TEXT, "")
    assert b.complete.await_count == 2
    assert result["status"] == "ok" and len(result["facts"]) == 1 and "rejected" not in result


@alpha_only
@pytest.mark.asyncio
@pytest.mark.parametrize("item", [
    fact("夏花葬送という同人小説を知っている", source_quote="原文に無い引用"),
    fact("夏花葬送という同人小説を知っている", source_quote=QUOTE, speaker="other"),
    fact("夏花葬送という同人小説を知っている", source_quote=QUOTE, importance="many"),
])
async def test_invalid_items_are_never_returned(extract, monkeypatch, item):
    backend(monkeypatch, extract, [{"facts": [item]}, {"facts": [item]}])
    result = await extract.extract_full_signals(USER_TEXT, "")
    assert result["status"] == "ok" and result["facts"] == [] and result["rejected"] == 1


@alpha_only
@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ['["not", "an", "object"]', '{"facts": "nope"}'])
async def test_schema_broken_output_is_still_an_error(extract, monkeypatch, raw):
    backend(monkeypatch, extract, [raw, raw])
    result = await extract.extract_full_signals(USER_TEXT, "")
    assert result["status"] == "error" and result["error"] == "invalid_extraction_schema"
    assert result["retryable"]


@alpha_only
@pytest.mark.asyncio
async def test_transport_error_is_still_an_error(extract, monkeypatch):
    backend(monkeypatch, extract, [TimeoutError("fixture"), TimeoutError("fixture")])
    result = await extract.extract_full_signals(USER_TEXT, "")
    assert result["status"] == "error" and result["error"].startswith("extract_transport:")


@alpha_only
@pytest.mark.asyncio
async def test_gate_ingest_stores_only_grounded_facts(extract, monkeypatch, tmp_path):
    from llm_mem0 import ingest
    monkeypatch.setenv("LLM_MEM0_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("MEM0_RELATION_EXTRACT_ENABLED", "false")
    grounded = fact("夏花葬送という同人小説を知っている", source_quote=QUOTE)
    payload = {"facts": [grounded, fact("ungrounded paraphrase")]}
    backend(monkeypatch, extract, [payload, payload])

    async def passthrough(mem, user_id, candidates, base_meta):
        return candidates, 0, [], []

    inserted = []

    async def insert(mem, user_id, f, base_meta):
        inserted.append(f)
        return {"results": [{"id": f"id-{len(inserted)}"}]}

    monkeypatch.setattr(ingest, "_dedup_candidates", passthrough)
    monkeypatch.setattr(ingest, "_insert_one", insert)
    monkeypatch.setattr(ingest, "_index_side_stores", AsyncMock())
    result = await ingest._add_via_gate(NS(), "u", USER_TEXT, "", "", {}, None)
    assert result["status"] == "ok" and result["stored"] == 1 and "error" not in result
    assert [(f["text"], f["source_quote"]) for f in inserted] == [(grounded["text"], QUOTE)]
