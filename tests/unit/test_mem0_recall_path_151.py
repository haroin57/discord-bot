"""Issue #151: the vendored Mem0 recall path (timing line, overlap, budgets).

Every test imports ``llm_mem0`` from this checkout's ``vendor/mem0-alpha``:
the shared venv may hold an older installed copy, so the fixture puts the
vendor directory first and drops any cached ``llm_mem0`` modules for the
duration of the test. Nothing here talks to Chroma, an LLM or the network;
``search_memories_smart`` runs against in-process doubles.
"""
from __future__ import annotations

import asyncio
import importlib
import logging
import socket
import sys
from pathlib import Path

import pytest

_VENDOR = Path(__file__).resolve().parents[2] / "vendor" / "mem0-alpha"
_QUERY = "where did the striped umbrella end up"  # >= 8 chars: keywords helper runs
_USER = "222333"


def _is_alpha_module(name: str) -> bool:
    return name == "llm_mem0" or name.startswith("llm_mem0.")


@pytest.fixture
def search(monkeypatch, tmp_path):
    """``llm_mem0.search`` imported from the worktree's vendor directory."""
    for name in [n for n in sys.modules if _is_alpha_module(n)]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.syspath_prepend(str(_VENDOR))
    monkeypatch.setenv("LLM_MEM0_STATE_DIR", str(tmp_path / "state"))
    module = importlib.import_module("llm_mem0.search")
    yield module
    executor = getattr(module, "_RECALL_EXECUTOR", None)
    if executor is not None:
        executor.shutdown(wait=False)
    for name in [n for n in sys.modules if _is_alpha_module(n)]:
        del sys.modules[name]


def _row(fid: str, distance: float) -> dict:
    return {"id": fid, "memory": f"fact {fid}", "score": distance, "metadata": {}}


class Doubles:
    """Recorder for the helper LLM calls and the retrieval fan-out."""

    def __init__(self, distance: float = 0.3):
        self.distance = distance
        self.llm_calls: list[str] = []
        self.timeouts: dict[str, object] = {}
        self.fanout_sets: list[list[str]] = []
        self.gate: asyncio.Event | None = None  # set => trio helpers wait on it
        self.cancelled = 0  # trio helpers cancelled while waiting on the gate
        self.fanout_delay = 0.0
        self.rerank_top: list[int] | None = [1, 2]  # None = malformed reply
        self.prompts: dict[str, str] = {}

    async def complete_json(self, *, system, user_message, model, max_tokens,
                            caller="llm", timeout_s=None, **kwargs):
        self.llm_calls.append(caller)
        self.timeouts[caller] = timeout_s
        self.prompts[caller] = user_message
        if caller == "search.rerank":
            return None if self.rerank_top is None else {"top": list(self.rerank_top)}
        if self.gate is not None:
            try:
                await self.gate.wait()
            except asyncio.CancelledError:
                self.cancelled += 1
                raise
        return {
            "search.rewrite_query": {"queries": ["canonical rewrite"]},
            "search.hyde": {"hypothetical": "hypothetical fact sentence"},
            "search.keyword_extract": {"keywords": ["umbrella", "striped"], "aliases": []},
        }.get(caller)

    async def multi(self, queries, user_id, *, limit, apply_distance_filter,
                    current_channel_id=None):
        self.fanout_sets.append(list(queries))
        if self.fanout_delay:
            await asyncio.sleep(self.fanout_delay)
        return [_row("m1", self.distance), _row("m2", self.distance + 0.1)]


@pytest.fixture
def doubles(search, monkeypatch):
    d = Doubles()

    async def identity_graph(candidates, user_id, *, current_channel_id=None):
        return candidates

    async def no_aliases(query, user_id):
        return []

    async def supported(rows):
        return rows

    async def zero(*args, **kwargs):
        return 0

    def denied(*args, **kwargs):
        raise AssertionError("network forbidden in recall unit tests")

    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setattr(socket, "create_connection", denied)
    d.originals = {name: getattr(search, name) for name in ("_search_multi_hybrid",)}
    monkeypatch.setattr(search, "complete_json", d.complete_json)
    monkeypatch.setattr(search, "_search_multi_hybrid", d.multi)
    monkeypatch.setattr(search, "_graph_expand_candidates", identity_graph)
    monkeypatch.setattr(search, "_expand_query_via_graph", no_aliases)
    monkeypatch.setattr(search, "_expand_query_via_morpho", lambda q: "")
    monkeypatch.setattr(search, "_filter_supported_facts", supported)
    monkeypatch.setattr(search, "_expand_episode_bundle", zero)
    monkeypatch.setattr(search, "_fire_recall_reinforcement", lambda rows: None)
    monkeypatch.setattr(search, "_get_mem0", lambda: None)
    for name in ("MEM0_FOK_ENABLED", "MEM0_CHEAP_FIRST_ENABLED", "MEM0_RECALL_TIMING_LOG",
                 "MEM0_HYDE_ENABLED", "MEM0_CHEAP_FIRST_SPECULATIVE",
                 "MEM0_CHEAP_FIRST_KEEP_RERANK", "MEM0_LLM_KEYWORDS_ENABLED",
                 "MEM0_RERANK_MAX_CANDIDATES", "MEM0_RERANK_SNIPPET_CHARS",
                 "MEM0_QUERY_VARIANTS_MAX", "MEM0_RECALL_HELPER_TIMEOUT_S",
                 "MEM0_RECALL_THREADS", "MEM0_HYBRID_ENABLED", "MEM0_PREWARM_OVERLAP_ENABLED",
                 "MEM0_QUERY_EMBED_CACHE_TTL_S", "MEM0_RERANK_FAILOPEN_GATED",
                 "MEM0_RELEVANCE_MAX_DISTANCE", "MEM0_HELPER_TIMEOUT_S",
                 "MEM0_RECALL_TOTAL_BUDGET_S"):
        monkeypatch.delenv(name, raising=False)
    return d


@pytest.fixture
def core_store(search, monkeypatch):
    """Core-memory provider double: one importance-5 Live fact per user."""
    from llm_mem0 import client

    state = {"calls": 0, "during_fill": None}

    async def get_all(user_id, *args, **kwargs):
        state["calls"] += 1
        if state["during_fill"] is not None:
            state["during_fill"]()
        return [{"id": "core1", "memory": "core fact", "user_id": user_id,
                 "metadata": {"importance": 5, "tier": 0}}]

    monkeypatch.setattr(client, "get_all_memories", get_all)
    monkeypatch.setattr(search, "_CORE_CACHE", {})
    return state


def _timing_lines(caplog) -> list[dict[str, str]]:
    out = []
    for record in caplog.records:
        message = record.getMessage()
        if message.startswith("[MEM0_RECALL_TIMING "):
            body = message[len("[MEM0_RECALL_TIMING "):-1]
            out.append(dict(part.split("=", 1) for part in body.split()))
    return out


def test_module_under_test_is_the_vendored_copy(search):
    vendored = (_VENDOR / "llm_mem0").resolve()
    assert Path(search.__file__).resolve() == vendored / "search.py"
    settings_module = sys.modules["llm_mem0.settings"]
    assert Path(settings_module.__file__).resolve() == vendored / "settings.py"
    assert "MEM0_RECALL_TIMING_LOG" in settings_module._SPECS


# ---------------------------------------------------------------------------
# 1. [MEM0_RECALL_TIMING ...] line
# ---------------------------------------------------------------------------
async def test_timing_line_on_rerank_path_has_stages_and_no_private_text(
        search, doubles, core_store, caplog):
    caplog.set_level(logging.INFO, logger="llm_mem0.search")
    result = await search.search_memories_smart(
        _QUERY, _USER, limit=3, rewrite=True, rerank=True, include_core=True,
        current_channel_id="111")
    assert [r["id"] for r in result] == ["core1", "m1", "m2"]
    lines = _timing_lines(caplog)
    assert len(lines) == 1
    line = lines[0]
    for key in ("total_ms", "pre_ms", "trio_ms", "rewrite_ms", "hyde_ms", "keywords_ms",
                "embed_ms", "fanout_ms", "graph_ms", "rerank_ms", "core_ms"):
        assert float(line[key]) >= 0.0, key
    assert line["path"] == "rerank"
    assert line["core"] == "fill"
    assert line["rerank_in"] == "2" and line["rerank_sent"] == "2"
    assert line["kept"] == "2"
    assert line["best_distance"] == "0.300"
    assert line["query_len"] == str(len(_QUERY))
    assert (line["rewrite_n"], line["hyde_n"], line["keywords_n"]) == ("1", "1", "1")
    assert line["queries"] == "4/4"
    assert line["rerank_model"] == search.settings.MEM0_RERANK_MODEL
    raw = next(r.getMessage() for r in caplog.records
               if r.getMessage().startswith("[MEM0_RECALL_TIMING"))
    for private in (_QUERY, "striped", _USER, "111", "fact m1", "core fact"):
        assert private not in raw


async def test_timing_line_reports_core_cache_hit_and_raced_fill(
        search, doubles, core_store, caplog):
    caplog.set_level(logging.INFO, logger="llm_mem0.search")
    await search.search_memories_smart(_QUERY, _USER, limit=3, rewrite=False, rerank=False,
                                       include_core=True)
    await search.search_memories_smart(_QUERY, _USER, limit=3, rewrite=False, rerank=False,
                                       include_core=True)
    # A write invalidating the core cache while a fill is in flight (C6).
    core_store["during_fill"] = lambda: search.invalidate_core_cache(_USER)
    search._CORE_CACHE.clear()
    await search.search_memories_smart(_QUERY, _USER, limit=3, rewrite=False, rerank=False,
                                       include_core=True)
    assert [line["core"] for line in _timing_lines(caplog)] == ["fill", "hit", "raced"]
    assert all(line["path"] == "plain" for line in _timing_lines(caplog))
    assert core_store["calls"] == 2


async def test_timing_flag_off_keeps_results_and_logs_nothing(
        search, doubles, core_store, caplog, monkeypatch):
    caplog.set_level(logging.INFO, logger="llm_mem0.search")
    on = await search.search_memories_smart(_QUERY, _USER, limit=3, include_core=True)
    monkeypatch.setattr(search, "_CORE_CACHE", {})
    monkeypatch.setenv("MEM0_RECALL_TIMING_LOG", "0")
    off = await search.search_memories_smart(_QUERY, _USER, limit=3, include_core=True)
    assert on == off
    assert len(_timing_lines(caplog)) == 1


async def test_cancelled_recall_still_logs_one_line(search, doubles, caplog):
    caplog.set_level(logging.INFO, logger="llm_mem0.search")
    doubles.gate = asyncio.Event()  # never set: the trio hangs
    task = asyncio.create_task(search.search_memories_smart(_QUERY, _USER, limit=3))
    for _ in range(400):
        await asyncio.sleep(0.005)
        if len(doubles.llm_calls) == 3:
            break
    assert sorted(doubles.llm_calls) == ["search.hyde", "search.keyword_extract",
                                         "search.rewrite_query"]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    lines = _timing_lines(caplog)
    assert len(lines) == 1 and lines[0]["path"] == "cancelled"


@pytest.mark.parametrize(("env", "distance", "path"), [
    ({"MEM0_FOK_ENABLED": "1"}, 1.5, "fok"),
    ({"MEM0_CHEAP_FIRST_ENABLED": "1"}, 0.2, "cheap_first"),
    ({"MEM0_CHEAP_FIRST_ENABLED": "1"}, 0.9, "rerank"),
])
async def test_timing_line_names_the_path_taken(
        search, doubles, caplog, monkeypatch, env, distance, path):
    caplog.set_level(logging.INFO, logger="llm_mem0.search")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    doubles.distance = distance
    await search.search_memories_smart(_QUERY, _USER, limit=3)
    (line,) = _timing_lines(caplog)
    assert line["path"] == path
    if "MEM0_CHEAP_FIRST_ENABLED" in env:
        assert line["cheap"] == ("confident" if path == "cheap_first" else "escalate")
        assert float(line["cheap_ms"]) >= 0.0


# ---------------------------------------------------------------------------
# 2. A6: embed the known variants while the helper trio runs
# ---------------------------------------------------------------------------
_KNOWN = [_QUERY, "alias form", "morpho variant"]
_LLM_VARIANTS = ["canonical rewrite", "hypothetical fact sentence", "umbrella striped"]


class _Emb:
    def __init__(self, embedding, index):
        self.embedding = embedding
        self.index = index


class FakeEmbedder:
    """OpenAI-style embedder that records every batched ``create`` input."""

    def __init__(self):
        self.inputs: list[list[str]] = []
        self.config = type("Cfg", (), {"model": "fake-embed", "embedding_dims": 2})()
        self.client = type("Client", (), {})()
        self.client.embeddings = type("Api", (), {})()
        self.client.embeddings.create = self._create
        self._pass_dimensions_to_api = False

    def _create(self, *, input, model, encoding_format, **kwargs):
        self.inputs.append(list(input))
        return type("Resp", (), {"data": [_Emb([float(len(t)), 1.0], i)
                                          for i, t in enumerate(input)]})()

    def embed(self, text, memory_action=None):
        self.inputs.append([text])
        return [float(len(text)), 1.0]


@pytest.fixture
def known_variants(search, doubles, monkeypatch):
    async def aliases(query, user_id):
        return ["alias form"]

    monkeypatch.setattr(search, "_expand_query_via_graph", aliases)
    monkeypatch.setattr(search, "_expand_query_via_morpho", lambda q: "morpho variant")
    monkeypatch.delenv("MEM0_PREWARM_OVERLAP_ENABLED", raising=False)


async def test_early_prewarm_gets_the_known_set_before_the_trio_resolves(
        search, doubles, known_variants, monkeypatch):
    doubles.gate = asyncio.Event()  # the trio cannot resolve until this is set
    seen = []

    async def prewarm(queries):
        seen.append((list(queries), doubles.gate.is_set()))
        doubles.gate.set()

    monkeypatch.setattr(search, "_prewarm_query_embeddings", prewarm)
    queries = await asyncio.wait_for(search._expand_queries(_QUERY, _USER, rewrite=True), 5)
    assert seen == [(_KNOWN, False)]
    assert queries == _KNOWN + _LLM_VARIANTS


async def test_overlap_flag_does_not_change_the_query_list(
        search, doubles, known_variants, monkeypatch):
    on = await search._expand_queries(_QUERY, _USER, rewrite=True)
    monkeypatch.setenv("MEM0_PREWARM_OVERLAP_ENABLED", "0")
    off = await search._expand_queries(_QUERY, _USER, rewrite=True)
    assert on == off == _KNOWN + _LLM_VARIANTS


@pytest.mark.parametrize(("overlap", "batches"), [
    ("1", [_KNOWN, _LLM_VARIANTS]),
    ("0", [_KNOWN + _LLM_VARIANTS]),
])
async def test_real_cache_second_batch_holds_only_llm_variants(
        search, doubles, known_variants, monkeypatch, overlap, batches):
    embedder = FakeEmbedder()
    mem = type("Mem", (), {"embedding_model": embedder})()
    monkeypatch.setattr(search, "_get_mem0", lambda: mem)
    monkeypatch.setenv("MEM0_QUERY_EMBED_CACHE_TTL_S", "60")
    monkeypatch.setenv("MEM0_PREWARM_OVERLAP_ENABLED", overlap)
    await search.search_memories_smart(_QUERY, _USER, limit=3, rewrite=True, rerank=True)
    assert embedder.inputs == batches
    cache = sys.modules["llm_mem0.query_embed_cache"]
    assert Path(cache.__file__).resolve() == (_VENDOR / "llm_mem0" / "query_embed_cache.py").resolve()


async def test_cancelling_mid_trio_leaves_no_pending_task(
        search, doubles, known_variants, monkeypatch):
    doubles.gate = asyncio.Event()  # never set
    started = asyncio.Event()

    async def prewarm(queries):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(search, "_prewarm_query_embeddings", prewarm)
    before = set(asyncio.all_tasks())
    task = asyncio.create_task(search._expand_queries(_QUERY, _USER, rewrite=True))
    await asyncio.wait_for(started.wait(), 5)
    for _ in range(400):
        if len(doubles.llm_calls) == 3:
            break
        await asyncio.sleep(0.005)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)
    leftover = {t for t in asyncio.all_tasks() if not t.done()} - before
    assert leftover == set()


def test_concurrent_cache_install_wraps_embed_once(search, monkeypatch):
    import threading
    import time as _time

    cache_mod = importlib.import_module("llm_mem0.query_embed_cache")
    original_init = cache_mod.QueryEmbeddingCache.__init__

    def slow_init(self, *args, **kwargs):
        _time.sleep(0.05)  # widen the check-then-set window
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(cache_mod.QueryEmbeddingCache, "__init__", slow_init)
    embedder = FakeEmbedder()
    original_embed = embedder.embed
    mem = type("Mem", (), {"embedding_model": embedder})()
    results = []
    threads = [threading.Thread(target=lambda: results.append(cache_mod.install(mem, 60, 16)))
               for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len({id(r) for r in results}) == 1
    assert results[0]._orig_embed == original_embed
    assert embedder.embed == results[0].embed


# ---------------------------------------------------------------------------
# 3. B2: a per-helper budget for the recall helpers
# ---------------------------------------------------------------------------
_RECALL_CALLERS = ("search.rewrite_query", "search.hyde", "search.keyword_extract",
                   "search.rerank")


@pytest.mark.parametrize(("raw", "expected"), [
    (None, 8.0), ("2.5", 2.5), ("0", None), ("-1", None), ("nan", None), ("inf", None),
    ("601", None), ("eight", None),
])
async def test_recall_helpers_get_their_own_budget(search, doubles, monkeypatch, raw, expected):
    # The per-call rule alone; section 9 covers it under the total budget.
    monkeypatch.setenv("MEM0_RECALL_TOTAL_BUDGET_S", "0")
    if raw is None:
        monkeypatch.delenv("MEM0_RECALL_HELPER_TIMEOUT_S", raising=False)
    else:
        monkeypatch.setenv("MEM0_RECALL_HELPER_TIMEOUT_S", raw)
    await search.search_memories_smart(_QUERY, _USER, limit=3, rewrite=True, rerank=True)
    # None = complete_json falls back to MEM0_HELPER_TIMEOUT_S, as before #151.
    assert doubles.timeouts == {caller: expected for caller in _RECALL_CALLERS}


async def test_hung_helper_fails_open_at_the_recall_budget(search, monkeypatch):
    import time as _time

    from llm_mem0 import auth

    class HangingBackend:
        async def complete(self, **kwargs):
            await asyncio.Event().wait()

    monkeypatch.setattr(auth, "get_auth_backend", lambda: HangingBackend())
    monkeypatch.setenv("MEM0_HELPER_TIMEOUT_S", "60")
    monkeypatch.setenv("MEM0_RECALL_HELPER_TIMEOUT_S", "0.05")
    t0 = _time.perf_counter()
    assert await asyncio.wait_for(search._rewrite_query(_QUERY), 5) == []
    assert await asyncio.wait_for(search._rerank_memories(
        _QUERY, [_row("m1", 0.9), _row("m2", 0.2)], top_k=1), 5) == [_row("m2", 0.2)]
    assert _time.perf_counter() - t0 < 3


# ---------------------------------------------------------------------------
# 4. C7: a bounded executor of its own for the recall fan-out
# ---------------------------------------------------------------------------
def _thread_name() -> str:
    import threading

    return threading.current_thread().name


async def _in_recall(search, fn, *args):
    token = search._IN_RECALL.set(True)
    try:
        return await search._recall_thread(fn, *args)
    finally:
        search._IN_RECALL.reset(token)


async def test_recall_pool_threads_are_named_bounded_and_sized_once(search, monkeypatch):
    monkeypatch.setenv("MEM0_RECALL_THREADS", "3")
    assert (await _in_recall(search, _thread_name)).startswith("mem0-recall")
    assert search._RECALL_EXECUTOR._max_workers == 3
    monkeypatch.setenv("MEM0_RECALL_THREADS", "5")  # read once: no effect now
    assert (await _in_recall(search, _thread_name)).startswith("mem0-recall")
    assert search._RECALL_EXECUTOR._max_workers == 3
    # Outside a smart recall (e.g. ingest's dedup search) the default pool runs it.
    assert not (await search._recall_thread(_thread_name)).startswith("mem0-recall")


async def test_recall_threads_zero_falls_back_to_the_default_pool(search, monkeypatch):
    monkeypatch.setenv("MEM0_RECALL_THREADS", "0")
    assert not (await _in_recall(search, _thread_name)).startswith("mem0-recall")
    assert search._RECALL_EXECUTOR is None and search._RECALL_POOL_SIZE == 0


async def test_recall_thread_propagates_context_vars(search, monkeypatch):
    from contextvars import ContextVar

    monkeypatch.setenv("MEM0_RECALL_THREADS", "2")
    probe: ContextVar[str] = ContextVar("probe_151", default="unset")
    probe.set("from-the-loop")
    token = search._AS_OF.set(12345)
    try:
        got = await _in_recall(search, lambda: (probe.get(), search._AS_OF.get(), _thread_name()))
    finally:
        search._AS_OF.reset(token)
    assert got[:2] == ("from-the-loop", 12345)
    assert got[2].startswith("mem0-recall")


async def test_smart_recall_fanout_uses_the_pool_but_a_dedup_search_does_not(
        search, doubles, monkeypatch):
    monkeypatch.setenv("MEM0_RECALL_THREADS", "2")
    monkeypatch.setenv("MEM0_HYBRID_ENABLED", "0")
    monkeypatch.setattr(search, "_search_multi_hybrid", doubles.originals["_search_multi_hybrid"])
    monkeypatch.setattr(search, "_get_mem0", lambda: object())
    names: list[str] = []

    def mem_search(mem, *, query, user_id, limit):
        names.append(_thread_name())
        return {"results": [_row("m1", 0.3)]}

    monkeypatch.setattr(search, "mem_search", mem_search)
    result = await search.search_memories_smart(_QUERY, _USER, limit=3, rewrite=True, rerank=True)
    assert [r["id"] for r in result] == ["m1"]
    assert len(names) == 4 and all(n.startswith("mem0-recall") for n in names)
    names.clear()
    await search.search_memories(_QUERY, _USER, limit=3)  # how ingest's dedup calls it
    assert names and not any(n.startswith("mem0-recall") for n in names)


# ---------------------------------------------------------------------------
# 5. C8: optional cap on the sub-queries
# ---------------------------------------------------------------------------
_ALL_VARIANTS = [_QUERY, "alias one", "alias two", "morpho variant", "canonical rewrite",
                 "hypothetical fact sentence", "umbrella striped"]


@pytest.fixture
def many_variants(search, doubles, monkeypatch):
    async def aliases(query, user_id):
        return ["alias one", "alias two"]

    monkeypatch.setattr(search, "_expand_query_via_graph", aliases)
    monkeypatch.setattr(search, "_expand_query_via_morpho", lambda q: "morpho variant")


@pytest.mark.parametrize(("cap", "expected"), [
    ("0", _ALL_VARIANTS),
    ("7", _ALL_VARIANTS),
    ("4", [_QUERY, "morpho variant", "hypothetical fact sentence", "umbrella striped"]),
    ("6", [_QUERY, "alias one", "morpho variant", "canonical rewrite",
           "hypothetical fact sentence", "umbrella striped"]),
    ("1", [_QUERY]),
])
async def test_query_variant_cap_keeps_the_most_specific_in_order(
        search, doubles, many_variants, monkeypatch, caplog, cap, expected):
    caplog.set_level(logging.INFO, logger="llm_mem0.search")
    monkeypatch.setenv("MEM0_QUERY_VARIANTS_MAX", cap)
    await search.search_memories_smart(_QUERY, _USER, limit=3, rewrite=True, rerank=True)
    assert doubles.fanout_sets == [expected]
    (line,) = _timing_lines(caplog)
    assert line["queries"] == f"{len(expected)}/{len(_ALL_VARIANTS)}"


async def test_query_variant_cap_without_rewrite(search, doubles, many_variants, monkeypatch):
    monkeypatch.setenv("MEM0_QUERY_VARIANTS_MAX", "2")
    assert await search._expand_queries(_QUERY, _USER, rewrite=False) == [_QUERY, "morpho variant"]


# ---------------------------------------------------------------------------
# 6. B1: knobs that drop LLM stages (all off / unchanged by default)
# ---------------------------------------------------------------------------
_TRIO = ("search.hyde", "search.keyword_extract", "search.rewrite_query")


@pytest.fixture
def cheap_first(monkeypatch):
    monkeypatch.setenv("MEM0_CHEAP_FIRST_ENABLED", "1")
    monkeypatch.setenv("MEM0_CHEAP_FIRST_SPECULATIVE", "1")


async def test_speculative_trio_is_cancelled_when_the_cheap_read_is_confident(
        search, doubles, cheap_first):
    doubles.distance = 0.2  # below the 0.75 escalation threshold
    doubles.gate = asyncio.Event()  # the trio would never finish on its own
    doubles.fanout_delay = 0.05  # the trio has started by the time the cheap read lands
    before = set(asyncio.all_tasks())
    result = await asyncio.wait_for(search.search_memories_smart(_QUERY, _USER, limit=3), 5)
    assert [r["id"] for r in result] == ["m1", "m2"]
    assert sorted(doubles.llm_calls) == sorted(_TRIO)  # started speculatively ...
    assert doubles.cancelled == 3  # ... and cancelled, never awaited to completion
    await asyncio.sleep(0)
    assert {t for t in asyncio.all_tasks() if not t.done()} - before == set()
    assert len(doubles.fanout_sets) == 1  # no escalation


async def test_speculative_trio_is_reused_on_escalation(search, doubles, cheap_first):
    doubles.distance = 0.9  # at/above the threshold: escalate
    result = await search.search_memories_smart(_QUERY, _USER, limit=3)
    assert [r["id"] for r in result] == ["m1", "m2"]
    assert sorted(doubles.llm_calls) == sorted((*_TRIO, "search.rerank"))
    cheap_set, full_set = doubles.fanout_sets
    assert cheap_set == [_QUERY]
    assert full_set == [_QUERY, *_LLM_VARIANTS]


async def test_speculation_needs_cheap_first(search, doubles, monkeypatch):
    monkeypatch.setenv("MEM0_CHEAP_FIRST_SPECULATIVE", "1")  # cheap-first itself off
    await search.search_memories_smart(_QUERY, _USER, limit=3)
    assert sorted(doubles.llm_calls) == sorted((*_TRIO, "search.rerank"))
    assert len(doubles.fanout_sets) == 1


@pytest.mark.parametrize("keep", ["0", "1"])
async def test_confident_cheap_path_can_keep_the_rerank(search, doubles, monkeypatch, caplog, keep):
    caplog.set_level(logging.INFO, logger="llm_mem0.search")
    monkeypatch.setenv("MEM0_CHEAP_FIRST_ENABLED", "1")
    monkeypatch.setenv("MEM0_CHEAP_FIRST_KEEP_RERANK", keep)
    doubles.distance = 0.2
    doubles.rerank_top = [2]
    result = await search.search_memories_smart(_QUERY, _USER, limit=3)
    if keep == "1":
        assert doubles.llm_calls == ["search.rerank"]
        assert [r["id"] for r in result] == ["m2"]
    else:
        assert doubles.llm_calls == []
        assert [r["id"] for r in result] == ["m1", "m2"]
    (line,) = _timing_lines(caplog)
    assert line["path"] == "cheap_first"


async def test_llm_keywords_can_be_switched_off(search, doubles, monkeypatch):
    monkeypatch.setenv("MEM0_LLM_KEYWORDS_ENABLED", "0")
    queries = await search._expand_queries(_QUERY, _USER, rewrite=True)
    assert "search.keyword_extract" not in doubles.llm_calls
    assert queries == [_QUERY, "canonical rewrite", "hypothetical fact sentence"]


def _candidates(prompt: str) -> list[str]:
    return [part.split("</untrusted_candidate>", 1)[0]
            for part in prompt.split("<untrusted_candidate>")[1:]]


@pytest.mark.parametrize(("cap", "sent"), [("0", 10), ("5", 5), ("2", 3), ("40", 10)])
async def test_rerank_candidate_cap_never_below_top_k(search, doubles, monkeypatch, cap, sent):
    monkeypatch.setenv("MEM0_RERANK_MAX_CANDIDATES", cap)
    rows = [_row(f"r{i}", 0.1 + i / 100) for i in range(10)]
    doubles.rerank_top = [sent, sent + 1]  # the second index is outside the pool
    picked = await search._rerank_memories(_QUERY, rows, top_k=3)
    assert len(_candidates(doubles.prompts["search.rerank"])) == sent
    assert [r["id"] for r in picked] == [f"r{sent - 1}"]


async def test_rerank_fallback_uses_the_capped_pool(search, doubles, monkeypatch):
    monkeypatch.setenv("MEM0_RERANK_MAX_CANDIDATES", "4")
    doubles.rerank_top = None  # malformed reply -> fail open
    rows = [_row(f"r{i}", 0.1 + i / 100) for i in range(10)]
    assert [r["id"] for r in await search._rerank_memories(_QUERY, rows, top_k=3)] == [
        "r0", "r1", "r2"]


@pytest.mark.parametrize(("chars", "budget"), [(None, 1300), ("400", 400), ("50", 400),
                                                ("900", 900), ("5000", 1300)])
async def test_rerank_snippet_budget_is_clamped(search, doubles, monkeypatch, chars, budget):
    if chars is None:
        monkeypatch.delenv("MEM0_RERANK_SNIPPET_CHARS", raising=False)
    else:
        monkeypatch.setenv("MEM0_RERANK_SNIPPET_CHARS", chars)
    text = "previous context. " * 200 + "the striped umbrella is in the hall." + " tail." * 300
    await search._rerank_memories(_QUERY, [{**_row("long", 0.2), "memory": text}], top_k=1)
    (snippet,) = _candidates(doubles.prompts["search.rerank"])
    # head + middle + tail windows of min(300, (budget - 6) // 3) chars, two " … ".
    assert len(snippet) == 3 * min(300, (budget - 6) // 3) + 6 <= budget


# ---------------------------------------------------------------------------
# 7. The rerank fail-open goes through the plain path's distance gate
# ---------------------------------------------------------------------------
_MIXED = [("far", 1.5), ("near", 0.3), ("farther", 1.9), ("mid", 0.9)]  # gate: 1.2


def _mixed_rows() -> list[dict]:
    return [_row(fid, distance) for fid, distance in _MIXED]


@pytest.mark.parametrize(("gated", "expected"), [
    (None, ["near", "mid"]), ("1", ["near", "mid"]), ("0", ["near", "mid", "far"]),
])
async def test_rerank_without_an_answer_fails_open_through_the_gate(
        search, doubles, monkeypatch, gated, expected):
    if gated is not None:
        monkeypatch.setenv("MEM0_RERANK_FAILOPEN_GATED", gated)
    doubles.rerank_top = None  # complete_json returned None
    picked = await search._rerank_memories(_QUERY, _mixed_rows(), top_k=3)
    assert [r["id"] for r in picked] == expected


@pytest.mark.parametrize(("gated", "expected"), [
    ("1", ["near", "mid"]), ("0", ["near", "mid", "far"]),
])
async def test_rerank_timeout_fails_open_through_the_gate(search, monkeypatch, gated, expected):
    from llm_mem0 import auth

    class HangingBackend:
        async def complete(self, **kwargs):
            await asyncio.Event().wait()

    monkeypatch.setattr(auth, "get_auth_backend", lambda: HangingBackend())
    monkeypatch.setenv("MEM0_RECALL_HELPER_TIMEOUT_S", "0.05")
    monkeypatch.setenv("MEM0_RERANK_FAILOPEN_GATED", gated)
    picked = await asyncio.wait_for(
        search._rerank_memories(_QUERY, _mixed_rows(), top_k=3), 5)
    assert [r["id"] for r in picked] == expected


@pytest.mark.parametrize(("gated", "ids", "field"), [
    ("1", ["m1"], "1/2"), ("0", ["m1", "m2"], "off"),
])
async def test_failed_rerank_in_a_recall_is_gated_and_logged(
        search, doubles, monkeypatch, caplog, gated, ids, field):
    caplog.set_level(logging.INFO, logger="llm_mem0.search")
    monkeypatch.setenv("MEM0_RERANK_FAILOPEN_GATED", gated)
    doubles.distance = 1.15  # m1 at 1.15 is inside the 1.2 gate, m2 at 1.25 is not
    doubles.rerank_top = None
    result = await search.search_memories_smart(_QUERY, _USER, limit=3)
    assert [r["id"] for r in result] == ids
    (line,) = _timing_lines(caplog)
    assert (line["path"], line["rerank_failopen"], line["rerank_gated"]) == (
        "rerank", "failed", field)
    assert line["kept"] == str(len(ids))


async def test_successful_rerank_logs_no_fail_open(search, doubles, caplog):
    caplog.set_level(logging.INFO, logger="llm_mem0.search")
    await search.search_memories_smart(_QUERY, _USER, limit=3)
    (line,) = _timing_lines(caplog)
    assert "rerank_failopen" not in line and "rerank_gated" not in line


# ---------------------------------------------------------------------------
# 8. The recall helper budget never exceeds the shared one; ints are seconds
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(("recall", "shared", "expected"), [
    (None, None, 8.0), (None, "5", 5.0), ("2.5", "5", 2.5), ("8", "60", 8.0),
    (None, "0", 8.0), (None, "nan", 8.0), ("0", "5", None),
])
def test_recall_helper_budget_is_clamped_to_the_shared_one(
        search, monkeypatch, recall, shared, expected):
    for name, raw in (("MEM0_RECALL_HELPER_TIMEOUT_S", recall), ("MEM0_HELPER_TIMEOUT_S", shared)):
        if raw is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, raw)
    assert search._recall_helper_timeout() == expected


@pytest.mark.parametrize(("recall", "shared", "expected"), [
    (8, 60.0, 8.0), (8.0, 5, 5.0), (3, 60, 3.0), (True, 60.0, None), (0, 60.0, None),
])
def test_recall_helper_budget_accepts_int_seconds(search, monkeypatch, recall, shared, expected):
    # Env values always parse as float; an int can only come from a caller
    # that sets the attribute directly. It used to inherit the 60 s silently.
    monkeypatch.setattr(search.settings, "MEM0_RECALL_HELPER_TIMEOUT_S", recall, raising=False)
    monkeypatch.setattr(search.settings, "MEM0_HELPER_TIMEOUT_S", shared, raising=False)
    assert search._recall_helper_timeout() == expected


# ---------------------------------------------------------------------------
# 9. One total budget per smart recall
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(("total", "low", "high"), [
    (None, 8.0, 8.0),   # 16 s total: 8 s per call still fits
    ("5", 3.0, 3.5),    # 5 s total - 1.5 s reserve: the room is the limit
])
async def test_helper_calls_get_the_smaller_of_budget_and_room(
        search, doubles, monkeypatch, total, low, high):
    if total is not None:
        monkeypatch.setenv("MEM0_RECALL_TOTAL_BUDGET_S", total)
    await search.search_memories_smart(_QUERY, _USER, limit=3)
    assert set(doubles.timeouts) == set(_RECALL_CALLERS)
    assert all(low <= value <= high for value in doubles.timeouts.values()), doubles.timeouts


async def test_helpers_out_of_room_are_skipped(search, doubles, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="llm_mem0.search")
    monkeypatch.setattr(search, "_HELPER_MIN_S", 100.0)  # more than the 16 s budget
    result = await search.search_memories_smart(_QUERY, _USER, limit=3)
    assert doubles.llm_calls == ["search.rerank"]
    assert doubles.fanout_sets == [[_QUERY]]
    assert [r["id"] for r in result] == ["m1", "m2"]


async def test_rerank_out_of_room_is_skipped_and_gated(search, doubles, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="llm_mem0.search")
    monkeypatch.setattr(search, "_RERANK_MIN_S", 100.0)
    doubles.distance = 1.15  # m1 inside the 1.2 gate, m2 outside
    result = await search.search_memories_smart(_QUERY, _USER, limit=3)
    assert "search.rerank" not in doubles.llm_calls
    assert [r["id"] for r in result] == ["m1"]
    (line,) = _timing_lines(caplog)
    assert (line["rerank_failopen"], line["rerank_gated"]) == ("budget", "1/2")
    assert 14000 <= int(line["rerank_left_ms"]) <= 16000
    assert "rerank_sent" not in line


async def test_total_budget_off_keeps_per_call_budgets(search, doubles, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="llm_mem0.search")
    monkeypatch.setenv("MEM0_RECALL_TOTAL_BUDGET_S", "0")
    monkeypatch.setattr(search, "_HELPER_MIN_S", 100.0)
    monkeypatch.setattr(search, "_RERANK_MIN_S", 100.0)
    await search.search_memories_smart(_QUERY, _USER, limit=3)
    assert doubles.timeouts == {caller: 8.0 for caller in _RECALL_CALLERS}
    (line,) = _timing_lines(caplog)
    assert "rerank_left_ms" not in line


@pytest.mark.parametrize(("total", "outcome"), [("0.7", ["m1"]), ("0", "timeout")])
async def test_double_timeout_returns_gated_memories_inside_the_total_budget(
        search, doubles, monkeypatch, caplog, total, outcome):
    """Trio and rerank both hang. With the total budget the recall ends
    inside it with the gated plain result; without it, the two per-call
    budgets back to back overrun the caller's deadline and the turn gets
    nothing (the 20 s / 8 s / 16 s arithmetic, scaled down)."""
    import time as _time

    from llm_mem0 import auth
    from llm_mem0.llm import complete_json

    class HangingBackend:
        async def complete(self, **kwargs):
            await asyncio.Event().wait()

    caplog.set_level(logging.INFO, logger="llm_mem0.search")
    monkeypatch.setattr(search, "complete_json", complete_json)
    monkeypatch.setattr(auth, "get_auth_backend", lambda: HangingBackend())
    monkeypatch.setattr(search, "_RECALL_RESERVE_S", 0.05)
    monkeypatch.setattr(search, "_RERANK_MIN_S", 0.1)
    monkeypatch.setattr(search, "_HELPER_MIN_S", 0.02)
    monkeypatch.setenv("MEM0_RECALL_HELPER_TIMEOUT_S", "0.5")
    monkeypatch.setenv("MEM0_RECALL_TOTAL_BUDGET_S", total)
    doubles.distance = 1.15  # m1 inside the gate, m2 outside
    caller_deadline = 0.9  # stands in for the bot's MEM0_RECALL_TIMEOUT_S
    t0 = _time.perf_counter()
    if outcome == "timeout":
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(
                search.search_memories_smart(_QUERY, _USER, limit=3), caller_deadline)
        return
    result = await asyncio.wait_for(
        search.search_memories_smart(_QUERY, _USER, limit=3), caller_deadline)
    assert _time.perf_counter() - t0 < caller_deadline
    assert [r["id"] for r in result] == outcome
    (line,) = _timing_lines(caplog)
    assert line["rerank_failopen"] in ("failed", "budget")
    assert line["rerank_gated"] == "1/2"


# ---------------------------------------------------------------------------
# 10. The kept cheap-first rerank expands the episode bundle like the full path
# ---------------------------------------------------------------------------
async def test_kept_cheap_rerank_matches_the_full_rerank_path(search, doubles, monkeypatch):
    async def bundle(reranked, user_id, current_channel_id):
        reranked.append({"id": "ep1", "memory": "episode sibling", "metadata": {},
                         "_episode_bundle": True})
        return 1

    monkeypatch.setattr(search, "_expand_episode_bundle", bundle)
    doubles.distance = 0.2  # the cheap tier is confident
    doubles.rerank_top = [2]
    full = await search.search_memories_smart(_QUERY, _USER, limit=3)
    monkeypatch.setenv("MEM0_CHEAP_FIRST_ENABLED", "1")
    monkeypatch.setenv("MEM0_CHEAP_FIRST_KEEP_RERANK", "1")
    doubles.llm_calls.clear()
    kept = await search.search_memories_smart(_QUERY, _USER, limit=3)
    assert doubles.llm_calls == ["search.rerank"]  # answered by the cheap tier
    assert [r["id"] for r in kept] == [r["id"] for r in full] == ["m2", "ep1"]


# ---------------------------------------------------------------------------
# 11. Defaults, cancellation and concurrency
# ---------------------------------------------------------------------------
_GOLDEN_ROWS = [
    {"id": "g1", "memory": "the striped umbrella is in the hall closet", "score": 0.31,
     "metadata": {"scope": "global", "valid_from": 1700000000}},
    {"id": "g2", "memory": ("long context. " * 120) + "the striped umbrella was lent to a friend"
     + (" more." * 200), "score": 0.42,
     "metadata": {"condition": "only on rainy days " * 40}},
    {"id": "g3", "memory": "umbrella {braces} test", "score": 0.95,
     "metadata": {"created_at_unix": 1690000000}},
]
# Captured from the pre-#151 code (63e2c6d) with this input and these doubles.
# With default settings #151 may only change latency, so the sub-queries and
# the rerank prompt must be byte-identical to that capture.
_GOLDEN_RERANK_PROMPT = (1834, "cf28e028a87022dbc4222a17015b5f69400fee80baf0421aabfc8b6c9cbf6a5e")


async def test_defaults_keep_the_pre_151_sub_queries_and_rerank_prompt(
        search, doubles, known_variants, monkeypatch):
    import hashlib

    async def multi(queries, user_id, *, limit, apply_distance_filter, current_channel_id=None):
        doubles.fanout_sets.append(list(queries))
        return [dict(row, metadata=dict(row["metadata"])) for row in _GOLDEN_ROWS]

    monkeypatch.setattr(search, "_search_multi_hybrid", multi)
    result = await search.search_memories_smart(_QUERY, _USER, limit=3)
    assert doubles.fanout_sets == [_KNOWN + _LLM_VARIANTS]
    prompt = doubles.prompts["search.rerank"]
    assert (len(prompt), hashlib.sha256(prompt.encode()).hexdigest()) == _GOLDEN_RERANK_PROMPT
    assert [r["id"] for r in result] == ["g1", "g2"]


async def test_cancel_while_the_early_prewarm_blocks_a_recall_worker(
        search, doubles, known_variants, monkeypatch, caplog):
    import threading

    caplog.set_level(logging.INFO, logger="llm_mem0.search")
    entered, release = threading.Event(), threading.Event()
    embedder = FakeEmbedder()
    create = embedder.client.embeddings.create

    def blocking_create(**kwargs):
        entered.set()
        release.wait(10)
        return create(**kwargs)

    embedder.client.embeddings.create = blocking_create
    mem = type("Mem", (), {"embedding_model": embedder})()
    monkeypatch.setattr(search, "_get_mem0", lambda: mem)
    monkeypatch.setenv("MEM0_QUERY_EMBED_CACHE_TTL_S", "60")
    doubles.gate = asyncio.Event()  # the trio is in flight as well
    before = set(asyncio.all_tasks())
    task = asyncio.create_task(search.search_memories_smart(_QUERY, _USER, limit=3))
    try:
        for _ in range(400):
            if entered.is_set() and len(doubles.llm_calls) == 3:
                break
            await asyncio.sleep(0.005)
        assert entered.is_set()  # the early prewarm holds a mem0-recall worker
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=2)
        # The recall ends at once although its worker thread is still blocked.
        assert task in done and task.cancelled()
        assert doubles.cancelled == 3
        await asyncio.sleep(0)
        assert {t for t in asyncio.all_tasks() if not t.done()} - before == set()
        (line,) = _timing_lines(caplog)
        assert line["path"] == "cancelled"
    finally:
        release.set()
    # Once the worker returns, the pool and the embedding cache serve the next recall.
    doubles.gate = None
    result = await asyncio.wait_for(search.search_memories_smart(_QUERY, _USER, limit=3), 5)
    assert [r["id"] for r in result] == ["m1", "m2"]


async def test_concurrent_recalls_share_the_bounded_pool(search, doubles, monkeypatch):
    import threading
    import time as _time

    monkeypatch.setenv("MEM0_HYBRID_ENABLED", "0")
    monkeypatch.setattr(search, "_search_multi_hybrid", doubles.originals["_search_multi_hybrid"])
    monkeypatch.setattr(search, "_get_mem0", lambda: object())
    lock = threading.Lock()
    state = {"active": 0, "peak": 0}
    names: set[str] = set()

    def mem_search(mem, *, query, user_id, limit):
        with lock:
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
            names.add(_thread_name())
        _time.sleep(0.02)
        with lock:
            state["active"] -= 1
        return {"results": [_row(f"m{user_id}", 0.3)]}

    monkeypatch.setattr(search, "mem_search", mem_search)
    users = [str(111000 + i) for i in range(24)]
    results = await asyncio.wait_for(asyncio.gather(*(
        search.search_memories_smart(_QUERY, user, limit=3) for user in users)), 30)
    assert [[r["id"] for r in rows] for rows in results] == [[f"m{u}"] for u in users]
    assert search._RECALL_EXECUTOR._max_workers == 8  # the default
    assert 2 <= state["peak"] <= 8
    assert names and all(name.startswith("mem0-recall") for name in names)
