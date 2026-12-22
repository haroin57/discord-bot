"""Per-message effort routing and markers (ADR-0079, B5)."""

from __future__ import annotations

import copy
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import anthropic
import httpx
import pytest

import config
from bot_pipeline import model as bot_model
from services import effort_markers as em
from services import session
from services.claude_api import entry, prefix_audit, router, session_store
from services.claude_api import tool_loop as tool_loop_module
from services.claude_api.client import OUTPUT_CONFIG
from services.claude_api.loop_contracts import AUTO_RESUME_DIRECTIVE, _CHECKPOINT_NOTE
from services.claude_api.message_codec import _normalize_history_for_api
from services.claude_api.microcompact import (
    microcompact_tool_results,
    reanchor_microcompact,
    sticky_microcompact,
)
from services.claude_api.request_shape import _inject_cache_breakpoints
from services.claude_api.stall import StallWatchdog
from services.claude_api.tool_loop import run_agent_loop
from services.stable_replay import StableReplayWindow
from tests import _entry_turn_harness as h

CHANNEL = 100000000000180
SUPPORTED = "claude-opus-5-5"
UNSUPPORTED = "claude-opus-4-8"
TOP = OUTPUT_CONFIG["effort"]
LOW = {"role": "system", "content": [], "output_config": {"effort": "low"}}
HIGH = {"role": "system", "content": [], "output_config": {"effort": "high"}}
RESTORE = {"role": "system", "content": [], "output_config": {"effort": TOP}}
ROUTED = em.EffortRoute("low", 5, {"short": True, "no_url": True})
NOT_ROUTED = em.EffortRoute(None, 5, {"short": True, "no_url": False})
# Both seen on 2026-12-22: an invalid value, and a marker sent to Opus 4.8.
OPUS_48_400 = (
    "output_config.effort requires a model that supports per-turn effort; "
    "this model does not"
)
PROBE_400 = (
    "messages.1.output_config.effort: Input should be 'low', 'medium', 'high', "
    "'xhigh' or 'max'"
)


@pytest.fixture(autouse=True)
def _state(tmp_state_dir, monkeypatch):
    for name in (
        "HISTORY_PERSIST_SENT_USER_TURN",
        "HISTORY_REPLAY_SENT_USER_TURN",
        "COMPACT_HISTORY_SENT_USER_CHARS",
        "CLAUDE_API_REPLAY_EXTRA_ROWS",
        "MICROCOMPACT_STICKY",
        "MICROCOMPACT_ON_REANCHOR",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config, "EFFORT_ROUTER_ENABLED", False)
    monkeypatch.setattr(config, "EFFORT_MARKERS_REPLAY", True)
    monkeypatch.setattr(em, "_disabled", {})
    monkeypatch.setattr(
        session, "_stable_api_replay_window", StableReplayWindow(max_channels=8),
    )
    monkeypatch.setattr("services.claude_api.retry._retry_budget", {})
    monkeypatch.setattr(session_store, "_session_sticky_model", {})
    assert TOP != "low"


def enable(monkeypatch) -> None:
    monkeypatch.setattr(config, "EFFORT_ROUTER_ENABLED", True)


def supported_model(monkeypatch) -> None:
    """Primary model takes markers; the shipped refusal fallback (Opus 4.8)."""
    monkeypatch.setattr(entry, "MODEL", SUPPORTED)
    monkeypatch.setattr(config, "FABLE_REFUSAL_FALLBACK_ENABLED", True)
    monkeypatch.setattr(config, "FABLE_REFUSAL_FALLBACK_MODEL", UNSUPPORTED)
    monkeypatch.setattr(config, "SERVER_SIDE_FALLBACK_ENABLED", True)


def persist(raw: str, *, marker=None, api_messages=None, channel: int = CHANNEL):
    user, assistant = session.build_compact_history_entries(
        raw, raw, "ok", author="alice", author_id="111",
        api_messages=api_messages, effort_marker=marker,
    )
    session.append_jsonl(channel, user)
    session.append_jsonl(channel, assistant)


def replay(channel: int = CHANNEL):
    return session.load_api_replay_channel(channel, 111)


def wire(messages: list[dict]) -> bytes:
    return json.dumps(messages, ensure_ascii=False, sort_keys=True).encode("utf-8")


def shape(messages: list[dict]) -> list[str]:
    return [
        m["output_config"]["effort"] if em.is_effort_marker(m) else m["role"]
        for m in messages
    ]


def plain(messages: list[dict]) -> list[dict]:
    """Request messages without cache_control, string content as one block."""
    out = []
    for message in messages:
        content = message["content"]
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        content = [
            {k: v for k, v in block.items() if k != "cache_control"}
            for block in content
        ]
        out.append({**message, "content": content})
    return out


def stored_rows(channel: int = CHANNEL) -> list[dict]:
    with open(session._history_file(channel), encoding="utf-8") as f:
        return [json.loads(line) for line in f]


def checks(text: str, **kw) -> dict[str, bool]:
    kw.setdefault("has_attachments", False)
    kw.setdefault("max_chars", 200)
    return router.effort_route_checks(text, user_id=111, **kw)


# --- router whitelist ----------------------------------------------------------


def test_plain_short_turn_passes_every_check():
    assert all(checks("おはよう").values())
    assert checks("おはよう")["lexicon_only"] is True
    # Non-strict: the cue checks only, no lexicon gate.
    assert "lexicon_only" not in checks("おはよう", strict=False)
    assert all(checks("今日は寒いね", strict=False).values())


# Strict mode (the default): only known chit-chat words route low.
STRICT_CHIT_CHAT = [
    "おはよう", "おはようございます！", "おやすみー", "ただいま", "おかえり〜",
    "ありがとう", "ありがと！", "thanks!", "thank you", "ごめんね", "なるほどね",
    "そっか", "そうなんだ", "わかった、ありがとう", "草", "すごい！", "えらい",
    "かわいい", "やったー！", "よかったー", "眠い…", "疲れたー", "おつかれさまです",
    "good morning", "good night", "lol nice", "wow", "了解です、ありがとうございます",
    "お疲れ様でした🙏", "そっかぁ、よかった",
]
# Harmless, but not in the lexicon: they fail safe to the configured effort.
# This is the price of the strict gate.
STRICT_UNKNOWN = [
    "今日寒いね", "お腹すいた", "雨すごいね", "猫飼いたい", "週末楽しみ",
    "ラーメン食べた", "眠すぎる", "肩こった", "コーヒー飲んでる", "散歩した",
    "映画よかった", "so sleepy", "i'm tired", "明日休みだ",
]


@pytest.mark.parametrize("text", STRICT_CHIT_CHAT)
def test_strict_chit_chat_still_routes_low(text):
    result = checks(text)
    assert all(result.values()), result


@pytest.mark.parametrize("text", STRICT_UNKNOWN)
def test_strict_unknown_text_fails_safe_on_the_lexicon_only(text):
    result = checks(text)
    assert [key for key, ok in result.items() if not ok] == ["lexicon_only"]
    # The same text passes every cue check without the gate.
    assert all(checks(text, strict=False).values())


@pytest.mark.parametrize(
    ("text", "kw", "failed"),
    [
        ("続けて", {}, "not_continuation"),
        ("はい", {}, "not_continuation"),
        ("やって", {}, "not_continuation"),
        ("yes do it", {}, "not_continuation"),
        ("go", {}, "not_continuation"),
        ("ok", {}, "not_continuation"),
        ("OK!", {}, "not_continuation"),
        ("deploy it", {}, "no_task_cue"),
        ("fix that", {}, "no_task_cue"),
        ("run the tests", {}, "no_task_cue"),
        ("デプロイして", {}, "no_task_cue"),
        ("直して", {}, "no_task_cue"),
        ("テスト回して", {}, "no_task_cue"),
        ("あれどうなった？", {}, "no_task_cue"),
        ("https://example.com/a 見て", {}, "no_url"),
        ("example.com/a www.example.com", {}, "no_url"),
        ("Traceback (most recent call last):\n  File \"a.py\", line 1\nValueError: x",
         {}, "no_code"),
        ("```py\nprint(1)\n```", {}, "no_code"),
        ("2番で", {"is_reply": True}, "not_reply"),
        ("2番で", {}, "not_continuation"),
        ("要約して", {"is_forward": True}, "not_forward"),
        ("おはよう", {"has_attachments": True}, "no_attachments"),
        ("あ" * 201, {}, "short"),
        ("おはよう", {"content_chars": 201}, "short"),
        ("どう思う", {}, "plain"),
        ("ニュース見た", {}, "no_mcp"),
        ("配当きた", {}, "no_invest"),
        ("前に話したやつ", {}, "no_recall"),
        ("おはよう", {"tier": router.TIER_DELIBERATE}, "not_deliberate"),
    ],
)
def test_turns_that_must_not_route_low(text, kw, failed):
    result = checks(text, **kw)
    assert result[failed] is False
    assert not all(result.values())


@pytest.mark.parametrize(
    ("text", "failed"),
    [
        # Confirmations and picks that start work.
        ("それやっといて", "no_go_cue"),
        ("じゃあそれで", "no_go_cue"),
        ("そうなんだ、じゃあ進めてもらっていい？", "no_go_cue"),
        ("もう一回", "no_go_cue"),
        ("how about the second option", "no_go_cue"),
        ("ok do that", "no_go_cue"),
        ("じゃあ2番目で", "no_go_cue"),
        # Operational / diagnostic questions.
        ("ログ見た？", "no_ops_cue"),
        ("本番に反映された？", "no_ops_cue"),
        ("なんでエラー出るの", "no_ops_cue"),
        ("このバグの原因わかる？", "no_ops_cue"),
        ("why is it slow", "no_ops_cue"),
        ("pythonのasyncioのデッドロック原因は", "no_ops_cue"),
        # Memory verbs.
        ("忘れて", "no_memory_verb"),
        ("forget that", "no_memory_verb"),
    ],
)
@pytest.mark.parametrize("strict", [True, False])
def test_work_starting_turns_never_route_low(text, failed, strict):
    result = checks(text, strict=strict)
    assert result[failed] is False
    assert not all(result.values())


# Inputs the third review found routed low (max_chars=80). Each must fail a
# cue check in BOTH modes: with EFFORT_ROUTER_STRICT=false the cue lists are
# all there is.
REVIEW_3_MUST_NOT_ROUTE_LOW = [
    # ops / liveness
    "動いてる？", "動いてない？", "止まってる？", "死んでる？", "つながらない",
    "繋がらない", "壊れた", "おかしい", "変だ", "治った？", "何が起きた？",
    "何があった？", "リスタート", "how come", "what went wrong", "not working",
    "doesn't work", "timeout", "stuck", "hung",
    # undo / retry
    "revert", "rollback", "ロールバック", "undo", "retry", "again", "redo",
    "もう1回", "もう１回", "もっかい", "再度",
    # work / lookups
    "メモっといて", "予定入れて", "明日の天気", "今日の天気は？", "ビットコイン",
    "今何時", "何時？", "まとめ", "tldr", "TL;DR",
    # stop / cancel
    "キャンセル", "やめて", "中止", "止めて", "終わらせて",
    # bare fragments
    "pls", "おねがいっ", "ん", "それ", "それそれ", "うーん、それ",
]


@pytest.mark.parametrize("strict", [True, False])
@pytest.mark.parametrize("text", REVIEW_3_MUST_NOT_ROUTE_LOW)
def test_review_inputs_never_route_low_in_either_mode(text, strict):
    result = checks(text, max_chars=80, strict=strict)
    cue_failures = [key for key, ok in result.items() if not ok and key != "lexicon_only"]
    assert cue_failures, result
    assert result.get("lexicon_only") is (False if strict else None)


def test_max_chars_is_inclusive_and_counts_full_content():
    assert checks("あ" * 200)["short"] is True
    assert checks("あ" * 10, max_chars=9)["short"] is False
    assert checks("おはよう", content_chars=200)["short"] is True


# --- pipeline ------------------------------------------------------------------


def model_input(*, message=None, **kw) -> bot_model.ModelInput:
    values = dict(
        bot=None,
        message=message or SimpleNamespace(
            author=SimpleNamespace(id=111), reference=None, message_snapshots=[],
        ),
        status=None, job=None, prompt="p", sessions={}, provider="claude",
        caller_is_admin=True, is_thread=False, raw_user_text="おはよう",
        image_paths=[], text_attachments=[], arbitrary_attachments=[],
        forced_model=None, forced_effort=None, active_skill_prompt="",
        tier_overrides={},
    )
    values.update(kw)
    return bot_model.ModelInput(**values)


def test_pipeline_routes_only_when_enabled(monkeypatch):
    assert bot_model._route_effort(model_input(), None) is None
    enable(monkeypatch)
    route = bot_model._route_effort(model_input(), None)
    assert route.level == "low" and route.chars == len("おはよう")
    assert all(route.checks.values())
    assert bot_model._route_effort(model_input(image_paths=["/x.png"]), None).level is None
    assert bot_model._route_effort(model_input(), "deliberate").level is None


def test_pipeline_reply_and_forward_never_route_low(monkeypatch):
    enable(monkeypatch)
    author = SimpleNamespace(id=111)
    reply = SimpleNamespace(
        author=author, reference=SimpleNamespace(message_id=222), message_snapshots=[],
    )
    forward = SimpleNamespace(
        author=author, reference=None, message_snapshots=[SimpleNamespace()],
    )
    for message in (reply, forward):
        route = bot_model._route_effort(model_input(message=message), None)
        assert route.level is None
    assert bot_model._route_effort(model_input(message=reply), None).checks["not_reply"] is False
    assert bot_model._route_effort(model_input(message=forward), None).checks["not_forward"] is False


def test_pipeline_counts_channel_delta_text(monkeypatch):
    from services.channel_context import TurnDeltaRecord

    enable(monkeypatch)
    record = TurnDeltaRecord(
        111, 222, True, trusted=("x" * 150,), untrusted=("y" * 60,),
    )
    route = bot_model._route_effort(model_input(channel_delta_record=record), None)
    assert route.chars == len("おはよう") + 210
    assert route.level is None and route.checks["short"] is False
    hidden = TurnDeltaRecord(
        111, 222, True, trusted=("x" * 150,), untrusted=("y" * 60,), inject=False,
    )
    assert bot_model._route_effort(model_input(channel_delta_record=hidden), None).level == "low"


def test_pipeline_skips_codex_and_effort_override(monkeypatch):
    enable(monkeypatch)
    monkeypatch.setattr(
        router, "effort_route_checks",
        MagicMock(side_effect=AssertionError("router consulted")),
    )
    assert bot_model._route_effort(model_input(provider="codex"), None) is None
    assert bot_model._route_effort(model_input(forced_effort="high"), None) is None


def test_pipeline_rejects_unknown_low_level(monkeypatch):
    enable(monkeypatch)
    monkeypatch.setattr(config, "EFFORT_ROUTER_LOW_EFFORT", "tiny")
    assert bot_model._route_effort(model_input(), None) is None


def test_pipeline_is_strict_unless_turned_off(monkeypatch):
    assert config.EFFORT_ROUTER_STRICT is True
    enable(monkeypatch)
    unknown = model_input(raw_user_text="今日は寒いね")
    route = bot_model._route_effort(unknown, None)
    assert route.level is None and route.checks["lexicon_only"] is False
    monkeypatch.setattr(config, "EFFORT_ROUTER_STRICT", False)
    route = bot_model._route_effort(unknown, None)
    assert route.level == "low" and "lexicon_only" not in route.checks


# --- previous turn -------------------------------------------------------------


def _tool_turn(tool_id: str, name: str = "Read") -> list[dict]:
    return [
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": tool_id, "name": name, "input": {}},
        ]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": tool_id, "content": "x" * 400},
        ]},
        {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
    ]


def test_previous_turn_plain():
    user = {"role": "user", "content": "a"}
    text = {"role": "assistant", "content": [{"type": "text", "text": "b"}]}
    assert router.previous_turn_plain([])
    assert router.previous_turn_plain([user, text])
    assert router.previous_turn_plain([user, *_tool_turn("t1"), user, dict(LOW), text])
    assert not router.previous_turn_plain([user, *_tool_turn("t1")])
    assert not router.previous_turn_plain([user, dict(LOW), *_tool_turn("t1")])
    server = {"role": "assistant", "content": [
        {"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {}},
    ]}
    assert not router.previous_turn_plain([user, server])
    paused = {"role": "assistant", "content": [{"type": "text", "text": _CHECKPOINT_NOTE}]}
    assert not router.previous_turn_plain([user, paused])
    resumed = {"role": "user", "content": f"x\n{AUTO_RESUME_DIRECTIVE}"}
    assert not router.previous_turn_plain([resumed, text])


@pytest.mark.parametrize(("answer", "plain_turn"), [
    ("どうしますか？", False),
    ("これで進めてよろしいですか", False),
    ("テストも回しますか。", False),
    ("今日はどうだった？", False),
    ("Shall I run it", False),
    ("I can do it now. Want me to open a PR?", False),
    ("Would you like the details", False),
    ("手順はこうです。\n1. ログを見る\n2. 直す", False),
    ("- 設定を変える\n- 再起動する", False),
    ("・ログ\n・設定", False),
    ("1) 調べる 2) 直す", False),
    ("やりましょうか。", False),
    ("どちらがいいですか", False),
    ("いかがでしょうか", False),
    ("A案とB案があります", False),
    ("what do you think", False),
    ("Let me know", False),
    ("よければ教えてください", False),
    ("おはようございます。", True),
    ("1.5倍くらいですね", True),
    ("Is it? I think so.", True),
])
def test_previous_answer_that_asked_or_planned_is_not_plain(answer, plain_turn):
    user = {"role": "user", "content": "a"}
    as_blocks = {"role": "assistant", "content": [{"type": "text", "text": answer}]}
    as_string = {"role": "assistant", "content": answer}
    assert router.previous_turn_plain([user, as_blocks]) is plain_turn
    assert router.previous_turn_plain([user, as_string]) is plain_turn
    # A list earlier in the turn counts even when the last text is plain.
    if not plain_turn and "\n" in answer:
        later = {"role": "assistant", "content": [{"type": "text", "text": "ok"}]}
        assert not router.previous_turn_plain([user, as_blocks, later])


# --- models, sendability, fail-safe matching -----------------------------------


@pytest.mark.parametrize(("model", "ok"), [
    ("claude-opus-5-5", True),
    ("claude-fable-5-2", True),
    ("claude-opus-5", True),
    ("claude-sonnet-5-5-20261101", True),
    (" Claude-Opus-5-5 ", True),
    ("claude-opus-4-8", False),
    ("claude-opus-5-5-preview", False),
    ("claude-opus-5-55", False),
    ("claude-opus-5-5-2026110", False),
    ("claude-fable-5-20260701", False),
    ("", False),
    (None, False),
])
def test_model_allowlist_is_exact_ids_plus_date(model, ok):
    assert em.supports_per_message_effort(model) is ok


def test_sendable_needs_every_fallback_and_is_disabled_per_model(monkeypatch, caplog):
    assert em.markers_sendable(SUPPORTED)
    assert em.markers_sendable(SUPPORTED, ("claude-opus-5",))
    assert not em.markers_sendable(SUPPORTED, (UNSUPPORTED,))
    with caplog.at_level(logging.WARNING):
        assert em.disable_effort_markers("claude-opus-5", "api_rejected")
        assert not em.disable_effort_markers("CLAUDE-OPUS-5", "api_rejected")
    assert sum("disabled" in r.getMessage() for r in caplog.records) == 1
    assert not em.markers_sendable(SUPPORTED, ("claude-opus-5",))
    assert em.markers_sendable(SUPPORTED)  # only the refused id is off
    monkeypatch.setattr(config, "EFFORT_MARKERS_REPLAY", False)
    assert not em.markers_sendable(SUPPORTED)


def test_request_sendable_follows_only_the_server_side_fallback(monkeypatch):
    fable = "claude-fable-5-2"
    monkeypatch.setattr(config, "FABLE_REFUSAL_FALLBACK_ENABLED", True)
    monkeypatch.setattr(config, "FABLE_REFUSAL_FALLBACK_MODEL", UNSUPPORTED)
    monkeypatch.setattr(config, "SERVER_SIDE_FALLBACK_ENABLED", True)
    monkeypatch.setattr(config, "SERVER_SIDE_FALLBACK_MODEL_PREFIXES", ("claude-fable",))
    # The client-side retry does not count: Opus 5.5 declares no `fallbacks`.
    assert em.server_fallback_models(SUPPORTED) == ()
    assert em.request_markers_sendable(SUPPORTED)
    # Fable declares `fallbacks` to Opus 4.8, which the server may answer with.
    assert em.server_fallback_models(fable) == (UNSUPPORTED,)
    assert not em.request_markers_sendable(fable)
    monkeypatch.setattr(config, "FABLE_REFUSAL_FALLBACK_MODEL", "claude-opus-5")
    assert em.request_markers_sendable(fable)
    monkeypatch.setattr(config, "FABLE_REFUSAL_FALLBACK_MODEL", UNSUPPORTED)
    monkeypatch.setattr(config, "SERVER_SIDE_FALLBACK_ENABLED", False)
    assert em.request_markers_sendable(fable)
    assert not em.request_markers_sendable(UNSUPPORTED)


def test_messages_for_model_drops_markers_only_for_models_without_them():
    messages = [{"role": "user", "content": "a"}, dict(LOW)]
    assert em.messages_for_model(messages, SUPPORTED) is messages
    assert em.messages_for_model(messages, UNSUPPORTED) == messages[:1]
    assert messages[1] == LOW  # the history itself is untouched
    plain_only = [{"role": "user", "content": "a"}]
    assert em.messages_for_model(plain_only, UNSUPPORTED) is plain_only
    em.disable_effort_markers(SUPPORTED, "api_rejected")
    assert em.messages_for_model(messages, SUPPORTED) == messages[:1]


def _api_error(cls, status: int, message: str | None):
    request = httpx.Request("POST", "http://test.invalid/v1/messages")
    body = None if message is None else {
        "type": "error", "error": {"type": "invalid_request_error", "message": message},
    }
    return cls(
        message or "error", response=httpx.Response(status, request=request), body=body,
    )


@pytest.mark.parametrize(("exc", "match"), [
    (_api_error(anthropic.BadRequestError, 400, PROBE_400), True),
    (_api_error(anthropic.BadRequestError, 400,
                "messages.3.output_config: Extra inputs are not permitted"), True),
    (_api_error(anthropic.BadRequestError, 400, OPUS_48_400), True),
    (_api_error(anthropic.BadRequestError, 400, "prompt is too long: 9 tokens > 1 maximum"),
     False),
    (_api_error(anthropic.BadRequestError, 400,
                "output_config.effort: Input should be 'low', 'medium' or 'high'"), False),
    (_api_error(anthropic.BadRequestError, 400,
                "per-message output_config.effort requires thinking to be enabled"), False),
    (_api_error(anthropic.BadRequestError, 400,
                "messages.1.content.0.text: field required (output_config)"), False),
    (_api_error(anthropic.BadRequestError, 400, None), False),
    (_api_error(anthropic.InternalServerError, 500, PROBE_400), False),
])
def test_rejection_matches_the_message_field_only(exc, match):
    assert em.is_effort_marker_rejection(exc) is match


# --- request pieces ------------------------------------------------------------


def test_normalize_keeps_the_marker_and_breakpoints_skip_it():
    history = [
        {"role": "user", "content": "a"}, dict(LOW),
        {"role": "assistant", "content": "b"},
        {"role": "user", "content": "c"}, dict(HIGH),
    ]
    normalized = _normalize_history_for_api(history)
    assert normalized[1] == LOW and normalized[4] == HIGH
    marked = _inject_cache_breakpoints(normalized)
    assert marked[1] == LOW and marked[4] == HIGH
    assert "cache_control" in marked[0]["content"][-1]
    assert "cache_control" in marked[3]["content"][-1]


def test_prefix_audit_includes_output_config_only_when_present():
    labels = dict(prefix_audit._components({"messages": [
        {"role": "user", "content": "a"}, dict(LOW),
    ]}))
    assert labels["messages[1].output_config"] == {"effort": "low"}
    assert "messages[0].output_config" not in labels


def test_live_marker_walks_the_markers_in_the_request():
    user = {"role": "user", "content": "a"}
    assert em.live_marker([user], TOP, None) is None
    assert em.live_marker([user], TOP, "low") == LOW
    assert em.live_marker([user, dict(LOW)], TOP, "low") is None
    assert em.live_marker([user, dict(LOW)], TOP, None) == RESTORE
    assert em.live_marker([user, dict(LOW), user, dict(HIGH)], TOP, "high") is None
    # /effort high: the top level is high, a replayed low still needs undoing.
    assert em.live_marker([user, dict(LOW)], "high", "high") == HIGH
    assert em.live_marker([user], "high", "high") is None
    assert em.requested_effort("high", ROUTED) == "high"
    assert em.requested_effort(None, ROUTED) == "low"
    assert em.requested_effort("bogus", None) is None


# --- persist and replay (session) ----------------------------------------------


def test_row_stores_a_marker_only_when_given():
    user, _ = session.build_compact_history_entries("x", "x", "y")
    assert "effort_marker" not in user
    user, _ = session.build_compact_history_entries(
        "x", "x", "y", effort_marker={"effort": "low"},
    )
    assert user["effort_marker"] == {"effort": "low"}


def test_replay_puts_back_exactly_the_stored_markers():
    persist("one", marker={"effort": "low"})
    persist("two")
    persist("three", marker={"effort": "high"})
    persist("four", marker={"effort": "bogus"})
    persist("five", marker="low")
    messages = replay()[0]
    assert shape(messages) == [
        "user", "low", "assistant",
        "user", "assistant",
        "user", "high", "assistant",
        "user", "assistant",
        "user", "assistant",
    ]
    assert messages[1] == LOW and messages[6] == HIGH


def test_non_reusable_rows_lose_their_marker(monkeypatch):
    from services import conversation_policy
    from services.work_context import current_conversation

    policy = SimpleNamespace(
        epoch=lambda: 2,
        audience_key=lambda owner, channel, private: f"{owner}:{channel}:{private}",
        filter_context_rows=lambda rows, *args, **kwargs: rows,
    )
    monkeypatch.setattr("services.memory_policy.get_memory_policy", lambda: policy)
    mine = f"111:{CHANNEL}:False"
    persist("stored", marker={"effort": "low"})
    token = current_conversation.set(
        SimpleNamespace(owner_id=111, channel_id=CHANNEL, private=False),
    )
    try:
        rows = conversation_policy.filter_rows([
            {"role": "user", "content": "a", "effort_marker": {"effort": "low"},
             "memory_epoch": 2, "audience_key": mine},
            {"role": "user", "content": "b", "effort_marker": {"effort": "low"},
             "memory_epoch": 1, "audience_key": mine},
        ])
        # The stored row carries no epoch / audience: not reusable either.
        messages = replay()[0]
    finally:
        current_conversation.reset(token)
    assert rows[0]["effort_marker"] == {"effort": "low"}
    assert "effort_marker" not in rows[1]
    assert shape(messages) == ["user"]
    # The policy filters a copy; the stored row keeps its marker.
    assert stored_rows()[0]["effort_marker"] == {"effort": "low"}


def test_rows_without_markers_replay_without_any():
    persist("one")
    persist("two", api_messages=_tool_turn("t1"))
    assert all("effort_marker" not in row for row in stored_rows())
    messages = replay()[0]
    assert not em.has_effort_markers(messages)
    assert "system" not in shape(messages)


def test_sanitize_and_prune_keep_the_marker_with_its_user_turn():
    persist("one", marker={"effort": "low"})
    # An expansion that sanitizes to nothing falls back to display text.
    session.append_jsonl(
        CHANNEL, {"role": "user", "content": "two", "effort_marker": {"effort": "high"}},
    )
    session.append_jsonl(CHANNEL, {
        "role": "assistant", "content": "shown",
        "api_messages": [{"role": "assistant", "content": [{"type": "text", "text": None}]}],
    })
    # An orphan tool_use is pruned; a marker inside an expansion is not ours.
    session.append_jsonl(CHANNEL, {"role": "user", "content": "three"})
    session.append_jsonl(CHANNEL, {
        "role": "assistant", "content": "shown",
        "api_messages": [
            dict(LOW),
            {"role": "assistant", "content": [
                {"type": "text", "text": "t"},
                {"type": "tool_use", "id": "orphan", "name": "Read", "input": {}},
            ]},
        ],
    })
    messages = replay()[0]
    assert shape(messages) == [
        "user", "low", "assistant", "user", "high", "assistant", "user", "assistant",
    ]
    assert messages[-1]["content"] == [{"type": "text", "text": "t"}]


def test_summary_fold_drops_folded_markers():
    persist("one", marker={"effort": "low"})
    persist("two", marker={"effort": "high"})
    session.append_jsonl(CHANNEL, {
        "role": "user", "content": "SUMMARY", "is_compact_summary": True,
        "keep_tail_rows": 2,
    })
    persist("three")
    messages = replay()[0]
    users = [m["content"] for m in messages if m["role"] == "user"]
    assert users == ["SUMMARY", "[発言者: alice]\ntwo", "[発言者: alice]\nthree"]
    assert [e for e in shape(messages) if e not in ("user", "assistant")] == ["high"]


def test_microcompact_keeps_markers_in_place():
    for i in range(4):
        persist(f"turn {i}", marker={"effort": "low"} if i % 2 == 0 else None,
                api_messages=_tool_turn(f"t{i}"))
    messages = replay()[0]
    before = shape(messages)
    assert "low" in before
    cleared, saved = microcompact_tool_results(
        messages, gap_minutes=120, gap_threshold_min=60, keep_recent=1,
    )
    assert saved > 0 and shape(cleared) == before
    sticky, _ = sticky_microcompact(
        CHANNEL, messages, gap_minutes=120, gap_threshold_min=60, keep_recent=1,
    )
    assert shape(sticky) == before
    forced, _ = reanchor_microcompact(CHANNEL, messages, keep_recent=1)
    assert shape(forced) == before


def test_stable_window_keeps_markers_stable(monkeypatch):
    monkeypatch.setattr(session, "MAX_MESSAGES_PER_CHANNEL", 2)
    monkeypatch.setenv("CLAUDE_API_REPLAY_EXTRA_ROWS", "2")
    persist("turn 0", marker={"effort": "low"})
    persist("turn 1")
    first = replay()[0]
    assert shape(first) == ["user", "low", "assistant", "user", "assistant"]
    # Appended turns keep the anchored window: the old bytes stay a prefix.
    persist("turn 2", marker={"effort": "high"})
    second = replay()[0]
    assert wire(second[:len(first)]) == wire(first)
    assert shape(second)[len(first):] == ["user", "high", "assistant"]
    # Past the extra budget the window re-anchors; a marker leaves only with
    # its own row and the rest stay verbatim.
    persist("turn 3")
    third = replay()[0]
    assert shape(third) == ["user", "high", "assistant", "user", "assistant"]
    assert third[1] == HIGH
    assert em.level_in_effect(third, TOP) == "high"


# --- live agent loop -----------------------------------------------------------


@pytest.fixture
async def watchdog():
    async with StallWatchdog(
        channel_id=1, status_callback=None,
        stall_threshold_s=999, idle_timeout_s=999, poll_interval_s=10,
    ) as wd:
        yield wd


def _client(*streams):
    calls: list[dict] = []
    queue = list(streams)
    client = MagicMock()

    def stream(**kwargs):
        calls.append(copy.deepcopy({"messages": kwargs["messages"]}))
        return queue.pop(0)

    client.beta.messages.stream = stream
    return client, calls


async def _loop(prompt, history, client, watchdog, *, execute_tool=None):
    return await run_agent_loop(
        prompt, CHANNEL, history=history, system_prompt="sys",
        tools_for_api=[{"name": "Read", "description": "", "input_schema": {}}],
        can_use_tool=lambda *_: (True, ""),
        execute_tool=execute_tool or AsyncMock(return_value="ok"),
        max_turns=5, stall_watchdog=watchdog, api_client=client, model=SUPPORTED,
        extra_betas=[], prior_turns=len(history),
    )


@pytest.mark.asyncio
async def test_marker_only_on_the_first_loop_call(watchdog):
    history: list[dict] = []
    client, calls = _client(h.end_turn("a"), h.end_turn("b"))
    await em.with_live_marker(dict(LOW), _loop("one", history, client, watchdog))
    await _loop("resume", history, client, watchdog)
    assert shape(history) == ["user", "low", "assistant", "user", "assistant"]
    assert calls[0]["messages"][1] == LOW
    assert em.live_effort_marker.get() is None


@pytest.mark.asyncio
async def test_nested_loop_does_not_inherit_the_marker(watchdog):
    sub_history: list[dict] = []
    sub_client, _ = _client(h.end_turn("sub"))

    async def run_tool(_name, _input):
        await _loop("sub", sub_history, sub_client, watchdog)
        return "ok"

    history: list[dict] = []
    client, calls = _client(h.tool_turn("tn"), h.end_turn("done"))
    await em.with_live_marker(
        dict(LOW), _loop("main", history, client, watchdog, execute_tool=run_tool),
    )
    assert history[1] == LOW and calls[1]["messages"][1] == LOW
    assert shape(sub_history) == ["user", "assistant"]


# --- whole turns through the provider (entry.call_with_tools) ------------------


@pytest.fixture
def provider(monkeypatch):
    h.install(monkeypatch)
    monkeypatch.setattr(entry, "execute_builtin_tool", AsyncMock(return_value="BODY"))
    supported_model(monkeypatch)
    monkeypatch.setenv("HISTORY_PERSIST_SENT_USER_TURN", "1")


async def turn(monkeypatch, prompt, *streams, route=None, **kw):
    token = em.current_turn_effort_route.set(route)
    try:
        return await h.run_turn(monkeypatch, prompt, CHANNEL, *streams, **kw)
    finally:
        em.current_turn_effort_route.reset(token)


def markers_in(call: dict) -> list[str]:
    return [m["output_config"]["effort"] for m in call["messages"] if em.is_effort_marker(m)]


def assert_prefix(earlier: dict, later: dict) -> None:
    """``later`` opens with every message ``earlier`` sent (cache-stable)."""
    before = plain(earlier["messages"])
    assert wire(plain(later["messages"])[:len(before)]) == wire(before)


def effort_lines(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if "effort_router" in r.getMessage()]


@pytest.mark.asyncio
async def test_default_flags_send_and_store_no_marker(monkeypatch, provider):
    _, first = await turn(monkeypatch, "hello", h.end_turn("hi"))
    _, second = await turn(monkeypatch, "again", h.tool_turn("t1"), h.end_turn("ok"),
                           forced_effort_override="high")
    for call in first + second:
        assert not any(m["role"] == "system" for m in call["messages"])
    assert all("effort_marker" not in row for row in stored_rows())


@pytest.mark.asyncio
async def test_routed_turns_persist_as_sent_and_replay_verbatim(
    monkeypatch, provider, caplog,
):
    with caplog.at_level(logging.INFO):
        _, first = await turn(
            monkeypatch, "hello", h.tool_turn("t1", thinking="a"),
            h.end_turn("hi", thinking="b"), route=ROUTED,
        )
        # The previous turn used a tool, so this one is not routed; low is
        # still in force, so a marker puts the top-level effort back.
        _, second = await turn(
            monkeypatch, "thanks", h.end_turn("np", thinking="c"), route=ROUTED,
        )
        _, third = await turn(
            monkeypatch, "nice", h.end_turn("yes", thinking="d"), route=ROUTED,
        )
        _, fourth = await turn(
            monkeypatch, "cool", h.end_turn("ok", thinking="e"), route=ROUTED,
        )
    # The marker sits right after the live user turn on every call of the turn.
    for call in first:
        assert call["messages"][1] == LOW and call["messages"][0]["role"] == "user"
    assert second[0]["messages"][-1] == RESTORE
    assert third[0]["messages"][-1] == LOW
    assert fourth[0]["messages"][-1]["role"] == "user"  # low already in force
    rows = stored_rows()
    assert [row.get("effort_marker") for row in rows if row["role"] == "user"] == [
        {"effort": "low"}, {"effort": TOP}, {"effort": "low"}, None,
    ]
    assert all("effort_marker" not in row for row in rows if row["role"] == "assistant")
    assert all(
        not em.is_effort_marker(m)
        for row in rows for m in row.get("api_messages") or []
    )
    # Every request opens with the previous request's bytes, markers and
    # thinking blocks included: nothing already sent is moved or re-derived.
    for earlier, later in ((first[-1], second[0]), (second[0], third[0]),
                           (third[0], fourth[0])):
        assert_prefix(earlier, later)
    assert any(
        b.get("type") == "thinking"
        for m in fourth[0]["messages"] if m["role"] == "assistant"
        for b in m["content"]
    )
    lines = effort_lines(caplog)
    assert len(lines) == 4
    assert "sent=true marker=low reason=routed" in lines[0]
    assert "sent=true marker=" + TOP + " reason=restore" in lines[1]
    assert "sent=true marker=low reason=routed" in lines[2]
    assert "sent=false marker=none reason=in_force" in lines[3]
    assert "short=True" in lines[0] and "hello" not in lines[0]


@pytest.mark.asyncio
async def test_unrouted_turn_logs_nothing_without_a_marker(monkeypatch, provider, caplog):
    with caplog.at_level(logging.INFO):
        await turn(monkeypatch, "hello", h.end_turn("hi"))
        await turn(monkeypatch, "there", h.end_turn("hi"), route=NOT_ROUTED)
    lines = effort_lines(caplog)
    assert len(lines) == 1 and "sent=false" in lines[0] and "reason=checks" in lines[0]
    assert "no_url=False" in lines[0]


@pytest.mark.parametrize(
    "text",
    ["マージ", "了解、マージ", "すごい、マージ", "サーバー", "コード", "データ", "おはよう、メール"],
)
def test_long_vowel_inside_a_word_is_not_dropped_by_the_lexicon_gate(text):
    # "マージ" (merge) must not be read as the reaction "マジ".
    checks = router.effort_route_checks(
        text, has_attachments=False, user_id=1, max_chars=200, strict=True
    )
    assert checks["lexicon_only"] is False


@pytest.mark.parametrize(
    "text", ["やったー", "へー", "ふーん", "すげー", "ただいま〜", "ありがとー", "すごーい", "マジ"]
)
def test_elongated_chit_chat_still_passes_the_lexicon_gate(text):
    checks = router.effort_route_checks(
        text, has_attachments=False, user_id=1, max_chars=200, strict=True
    )
    assert checks["lexicon_only"] is True


@pytest.mark.asyncio
async def test_forced_effort_live_and_replay(monkeypatch, provider):
    # The forced level must differ from the configured one (CLAUDE_EFFORT can
    # be set in the developer's shell), or the turn after it needs no marker.
    level = "high" if TOP != "high" else "xhigh"
    marker = {"role": "system", "content": [], "output_config": {"effort": level}}
    _, first = await turn(monkeypatch, "hello", h.end_turn("hi"), route=ROUTED)
    _, forced = await turn(
        monkeypatch, "think hard", h.end_turn("deep", thinking="f"),
        forced_effort_override=level,
    )
    # Top level is the /effort level, but the replayed low would win: undo it.
    assert forced[0]["output_config"] == {"effort": level}
    assert forced[0]["messages"][-1] == marker
    _, after = await turn(monkeypatch, "ok", h.end_turn("ok"))
    assert after[0]["output_config"] == OUTPUT_CONFIG
    assert markers_in(after[0]) == ["low", level, TOP]
    assert [row.get("effort_marker") for row in stored_rows() if row["role"] == "user"] == [
        {"effort": "low"}, {"effort": level}, {"effort": TOP},
    ]
    # Replay carries the forced turn's marker exactly where it was sent.
    assert_prefix(forced[0], after[0])


@pytest.mark.asyncio
async def test_forced_effort_without_markers_sends_none(monkeypatch, provider):
    await turn(monkeypatch, "hello", h.end_turn("hi"))
    _, forced = await turn(monkeypatch, "think", h.end_turn("x"),
                           forced_effort_override="high")
    assert markers_in(forced[0]) == []
    assert all("effort_marker" not in row for row in stored_rows())


@pytest.mark.asyncio
async def test_model_switch_leaves_earlier_history_byte_identical(monkeypatch, provider):
    _, first = await turn(monkeypatch, "hello", h.end_turn("hi", thinking="a"), route=ROUTED)
    _, other = await turn(
        monkeypatch, "next", h.end_turn("x"), route=ROUTED,
        forced_model_override=UNSUPPORTED,
    )
    # The unsupported model gets the history without any marker.
    assert markers_in(other[0]) == []
    assert "effort_marker" not in stored_rows()[2]
    _, back = await turn(monkeypatch, "back", h.end_turn("y"), route=ROUTED)
    # Back on a model that takes markers: turn one replays exactly as sent.
    assert_prefix(first[0], back[0])
    assert markers_in(back[0])[0] == "low"


@pytest.mark.asyncio
async def test_unsendable_turn_then_back_restores_the_replayed_low(monkeypatch, provider):
    _, first = await turn(monkeypatch, "hello", h.end_turn("hi"), route=ROUTED)
    _, other = await turn(
        monkeypatch, "next", h.end_turn("x"), forced_model_override=UNSUPPORTED,
    )
    assert markers_in(other[0]) == []
    assert "effort_marker" not in stored_rows()[2]
    # Back on the supported model and not routed: the low stored with turn
    # one is in force again, so this turn puts the top level back.
    _, back = await turn(monkeypatch, "back", h.end_turn("y"), route=NOT_ROUTED)
    assert back[0]["output_config"] == OUTPUT_CONFIG
    assert markers_in(back[0]) == ["low", TOP]
    assert back[0]["messages"][-1] == RESTORE
    assert_prefix(first[0], back[0])
    assert stored_rows()[4]["effort_marker"] == {"effort": TOP}


@pytest.mark.asyncio
async def test_restricted_turn_leaves_stored_markers_alone(monkeypatch, provider):
    await turn(monkeypatch, "hello", h.end_turn("hi"), route=ROUTED)
    path = session._history_file(CHANNEL)
    with open(path, "rb") as f:
        before = f.read()
    _, calls = await turn(
        monkeypatch, "hey", h.end_turn("hi"), route=ROUTED, restricted=True,
    )
    assert calls
    for call in calls:
        assert not any(m["role"] == "system" for m in call["messages"])
    # The rows already stored are byte-for-byte untouched; the restricted
    # turn's own rows carry no marker.
    with open(path, "rb") as f:
        assert f.read().startswith(before)
    rows = stored_rows()
    assert rows[0]["effort_marker"] == {"effort": "low"}
    assert len(rows) == 4
    assert all("effort_marker" not in row for row in rows[2:])


@pytest.mark.asyncio
async def test_default_config_sends_a_marker_for_a_routed_turn(monkeypatch, provider):
    # Shipped defaults: refusal fallback on, to Opus 4.8 (no per-turn effort).
    assert config.FABLE_REFUSAL_FALLBACK_ENABLED
    assert config.refusal_fallback_target(SUPPORTED) == UNSUPPORTED
    _, calls = await turn(monkeypatch, "hello", h.end_turn("hi"), route=ROUTED)
    assert calls[0]["messages"][-1] == LOW
    assert stored_rows()[0]["effort_marker"] == {"effort": "low"}


def refusal() -> h.FakeStream:
    return h.FakeStream(SimpleNamespace(
        content=[], stop_reason="refusal", id="msg_refused",
        usage=SimpleNamespace(
            input_tokens=10, output_tokens=0,
            cache_read_input_tokens=0, cache_creation_input_tokens=0,
        ),
    ))


@pytest.mark.asyncio
async def test_refusal_retry_on_the_fallback_drops_markers(monkeypatch, provider):
    monkeypatch.setattr(tool_loop_module, "_capture_refusal_request", lambda *a: None)
    text, first = await turn(
        monkeypatch, "hello", refusal(), h.end_turn("fine"), route=ROUTED,
    )
    assert "fine" in text
    assert first[0]["model"] == SUPPORTED and first[0]["messages"][-1] == LOW
    # The retry on Opus 4.8 is the same request without the marker.
    assert first[1]["model"] == UNSUPPORTED
    assert not any(m["role"] == "system" for m in first[1]["messages"])
    assert plain(first[1]["messages"]) == plain(first[0]["messages"][:-1])
    # The marker went to the primary, so the row stores it as sent.
    assert stored_rows()[0]["effort_marker"] == {"effort": "low"}
    # While the session is pinned to the fallback: no marker sent or stored.
    assert session_store._get_sticky_model(CHANNEL, 111) == UNSUPPORTED
    _, pinned = await turn(monkeypatch, "next", h.end_turn("ok"), route=ROUTED)
    assert pinned[0]["model"] == UNSUPPORTED
    assert not any(m["role"] == "system" for m in pinned[0]["messages"])
    assert "effort_marker" not in stored_rows()[2]
    # Pin gone (it lapses with the session): the stored marker is back verbatim.
    session_store._session_sticky_model.clear()
    _, back = await turn(monkeypatch, "again", h.end_turn("ok"), route=ROUTED)
    assert back[0]["model"] == SUPPORTED
    assert_prefix(first[0], back[0])


@pytest.mark.asyncio
async def test_fail_safe_trip_then_replay(monkeypatch, provider, caplog):
    _, first = await turn(monkeypatch, "hello", h.end_turn("hi"), route=ROUTED)
    rejected = _api_error(anthropic.BadRequestError, 400, PROBE_400)
    with caplog.at_level(logging.WARNING):
        text, second = await turn(
            monkeypatch, "again", h.FakeStream(exc=rejected), h.end_turn("fine"),
            route=ROUTED,
        )
    assert text == "fine"
    assert markers_in(second[0]) == ["low"] and markers_in(second[1]) == []
    assert em.markers_disabled_for(SUPPORTED)
    assert sum("disabled" in r.getMessage() for r in caplog.records) == 1
    assert "effort_marker" not in stored_rows()[2]
    # Rest of the process: the stored marker stays on disk, out of requests.
    _, third = await turn(monkeypatch, "more", h.end_turn("ok"), route=ROUTED)
    assert markers_in(third[0]) == []
    assert stored_rows()[0]["effort_marker"] == {"effort": "low"}
    # After a restart the stored marker is back verbatim (one rebuild).
    monkeypatch.setattr(em, "_disabled", {})
    _, fourth = await turn(monkeypatch, "later", h.end_turn("ok"), route=NOT_ROUTED)
    assert_prefix(first[0], fourth[0])


@pytest.mark.asyncio
async def test_unrelated_400_never_disables_markers(monkeypatch, provider):
    await turn(monkeypatch, "hello", h.end_turn("hi"), route=ROUTED)
    other = _api_error(anthropic.BadRequestError, 400, "prompt is too long: 9 tokens > 1")
    _, calls = await turn(monkeypatch, "again", h.FakeStream(exc=other), route=ROUTED)
    assert markers_in(calls[0]) == ["low"]
    assert not em.markers_disabled_for(SUPPORTED)


@pytest.mark.asyncio
async def test_kill_switch_drops_every_marker(monkeypatch, provider):
    await turn(monkeypatch, "hello", h.end_turn("hi"), route=ROUTED)
    monkeypatch.setattr(config, "EFFORT_MARKERS_REPLAY", False)
    _, calls = await turn(monkeypatch, "again", h.end_turn("ok"), route=ROUTED)
    assert markers_in(calls[0]) == []
    assert stored_rows()[0]["effort_marker"] == {"effort": "low"}


@pytest.mark.asyncio
async def test_marker_follows_the_verbatim_sent_user_turn(monkeypatch, provider):
    # PR-10 interaction: the stored sent turn replays verbatim, its marker
    # right after it, and breakpoints stay on user messages only.
    _, first = await turn(monkeypatch, "hello", h.end_turn("hi"), route=ROUTED)
    rows = stored_rows()
    assert rows[0]["sent_content"] == "hello"
    assert rows[0]["effort_marker"] == {"effort": "low"}
    _, second = await turn(monkeypatch, "next", h.end_turn("ok"), route=NOT_ROUTED)
    messages = second[0]["messages"]
    assert plain(messages[:2]) == plain(first[0]["messages"])
    assert shape(messages) == ["user", "low", "assistant", "user", TOP]
    for message in messages:
        has_breakpoint = isinstance(message["content"], list) and any(
            "cache_control" in block for block in message["content"]
        )
        assert not has_breakpoint or message["role"] == "user"
    assert "cache_control" in messages[0]["content"][-1]
    assert "cache_control" in messages[3]["content"][-1]


# --- side question -------------------------------------------------------------


@pytest.mark.asyncio
async def test_side_question_restores_its_own_effort_or_strips(monkeypatch):
    from services.claude_api import side_question as sq

    prior = [{"role": "user", "content": "a"}, dict(LOW),
             {"role": "assistant", "content": "b"}]
    monkeypatch.setattr(
        sq, "load_api_replay_channel",
        lambda _ch, _caller=None: session.ReplayLoad(list(prior), "", ""),
    )
    supported_model(monkeypatch)
    client, calls = _client(h.end_turn("answer"))
    await sq.answer_side_question(CHANNEL, "q", client, model=SUPPORTED)
    assert shape(calls[0]["messages"]) == ["user", "low", "assistant", "user", TOP]
    client, calls = _client(h.end_turn("answer"))
    await sq.answer_side_question(CHANNEL, "q", client, model=UNSUPPORTED)
    assert shape(calls[0]["messages"]) == ["user", "assistant", "user"]
