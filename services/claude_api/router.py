"""Tier router — リクエストを chat / deliberate に振り分ける（熟考 P2）。

deliberate tier では streaming を止めて planner → executor → (MAGI-lite) →
verifier → revise のパイプラインが走る。判定は bot.py（admin 確定後）で行い、
`call_with_tools(tier=...)` で伝搬する。restricted には適用しない
（entry.py 側でも tier=None 強制の二重ゲート）。

ユーザー決定（2026-07-02）: **積極自動** — 閾値低め（依頼型キーワード単発で
deliberate）。streaming 消失が増えるトレードオフは許容。明示ネガマーカー
（「さくっと」等）は、明示した検証水準を維持したうえで待ち時間に反映する。
表示量だけでは tier を下げない。全決定を log に残す。

v1 はヒューリスティック純関数。`DELIB_ROUTER_MODE="llm"` は将来の Haiku 分類の
差し替え口（decide_tier の interface は変えない）。
"""

from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass
from collections.abc import Mapping

from config import (
    DELIB_ROUTER_MIN_CHARS,
    DELIB_ROUTER_SCORE_THRESHOLD,
)
from services.response_preferences import ResponsePreferences, infer_preferences

log = logging.getLogger(__name__)

TIER_CHAT = "chat"
TIER_DELIBERATE = "deliberate"


@dataclass(frozen=True)
class RouteDecision:
    tier: str
    score: float
    reason: str
    judgment: bool = False  # 判断・評価系の問い（P5 MAGI-lite のトリガー）


# 明示マーカー（最優先・即決）
_FORCE_DELIB = ("じっくり", "熟考", "徹底的", "網羅的", "深掘り", "ちゃんと調べ")
_FORCE_CHAT = ("さくっと", "パッと", "即答", "今すぐ", "すぐ答え", "quickly", "immediately")

# 依頼型キーワード（+2）: 調査・分析・制作系の動詞/名詞
_TASK_KEYWORDS = (
    "調査", "調べて", "分析", "比較", "検討", "検証", "評価して", "レビュー",
    "設計", "計画", "戦略", "まとめて", "レポート", "実装して", "作って",
    "リファクタ", "デバッグ", "監査", "精査",
)

# 判断系（P5）: 賛否・二択・妥当性の問い
_JUDGMENT_RE = re.compile(
    r"(どっちが|どちらが|べきか|べき[？?]|賛否|是非|妥当|正しい[？?]|"
    r"良いと思う|どう思う|選ぶなら|おすすめはどれ|優先すべき)"
)


def route_request(
    raw_user_text: str, *, has_attachments: bool = False,
    auto_enabled: bool = True,
    preferences: ResponsePreferences | Mapping[str, object] | None = None,
) -> RouteDecision:
    """ヒューリスティック tier 判定（純関数・同期）。

    ``auto_enabled=False``（既定運用、2026-07-08 ユーザー決定）ではスコア
    ベースの自動昇格を行わない — deliberate に入るのは明示マーカー
    （「熟考」「じっくり」等）か /tier コマンドの強制指定（呼び出し側で
    処理）だけ。judgment フラグは tier と独立に返す（MAGI-lite の材料）。
    """
    text = (raw_user_text or "").strip()
    lower = text.lower()
    judgment = bool(_JUDGMENT_RE.search(text))
    reasons: list[str] = []

    # ``preferences`` is the already resolved turn/work specification when
    # supplied. A short display or fast first result does not waive verification.
    prefs = (
        preferences if isinstance(preferences, ResponsePreferences)
        else ResponsePreferences.from_dict(preferences) if preferences is not None
        else infer_preferences(text)
    )
    if prefs.evidence == "independent":
        marker = next((m for m in _FORCE_DELIB if m in text), "evidence:independent")
        return RouteDecision(TIER_DELIBERATE, 99.0, f"force_delib:{marker}", judgment)
    if prefs.wait == "immediate":
        for marker in _FORCE_CHAT:
            if marker in lower:
                return RouteDecision(TIER_CHAT, -99.0, f"force_chat:{marker}", judgment)

    if not auto_enabled:
        return RouteDecision(TIER_CHAT, 0.0, "auto_routing_disabled", judgment)

    score = 0.0
    hits = [kw for kw in _TASK_KEYWORDS if kw in lower]
    if hits:
        score += 2.0
        reasons.append(f"task_kw:{hits[:3]}")
    if len(text) >= 300:
        score += 2.0
        reasons.append("len>=300")
    elif len(text) >= DELIB_ROUTER_MIN_CHARS:
        score += 1.0
        reasons.append(f"len>={DELIB_ROUTER_MIN_CHARS}")
    n_questions = text.count("？") + text.count("?")
    bullet_lines = sum(
        1 for ln in text.splitlines() if ln.lstrip().startswith(("-", "・", "*"))
    )
    if n_questions >= 2 or bullet_lines >= 2:
        score += 1.0
        reasons.append("multi_ask")
    if has_attachments:
        score += 1.0
        reasons.append("attachments")
    if judgment:
        score += 1.0
        reasons.append("judgment")
    if len(text) < 20 and not hits:
        return RouteDecision(TIER_CHAT, score, "short_no_kw", judgment)

    tier = TIER_DELIBERATE if score >= DELIB_ROUTER_SCORE_THRESHOLD else TIER_CHAT
    return RouteDecision(tier, score, ",".join(reasons) or "no_signal", judgment)


# ADR-0079 effort router: a whitelist. A low level holds for the whole tool
# loop of the turn, so anything that may start work stays at the configured
# effort; when unsure, the turn is not routed low.
_URL_RE = re.compile(r"https?://|www\.|discord\.com/channels/", re.IGNORECASE)
_CODE_RE = re.compile(
    r"```|Traceback \(most recent call last\)|^\s*File \".*\", line \d+|"
    r"\b\w+(Error|Exception)\b|^\s*(\$|>>>) ",
    re.MULTILINE,
)
# Bare continuations / acknowledgements: after a plan or a checkpoint these
# start (or resume) the work.
_ACK_WORDS = frozenset({
    "はい", "うん", "ええ", "おけ", "おk", "ok", "okay", "okey", "k", "yes", "yep",
    "yeah", "y", "sure", "go", "go ahead", "do it", "yes do it", "proceed",
    "continue", "next", "please", "lgtm", "了解", "りょ", "りょうかい", "承知",
    "続けて", "つづけて", "続き", "続きを", "続行", "次", "次へ", "やって",
    "やっちゃって", "お願い", "おねがい", "お願いします", "よろしく",
    "それで", "それでいい", "それでお願い", "いいよ", "いいね", "いけ", "進めて",
    "ゴー", "どうぞ", "頼む", "たのむ", "はーい", "はいはい", "うんうん",
    "おっけー", "おっけ", "オッケー", "オッケ", "おk", "それな",
})
_SELECTION_RE = re.compile(r"^(\d+|[a-zA-Z]|[一二三四五]|[①-⑨])\s*(番|つ目|案|で|にする|で行こう|で!|$)")
_EN_TASK_RE = re.compile(
    r"\b(deploy|fix|run|test|tests|build|check|find|search|look ?up|write|create|"
    r"make|update|upgrade|delete|remove|install|merge|push|commit|review|"
    r"summari[sz]e|translate|explain|show|list|open|read|investigate|debug|"
    r"refactor|implement|add|change|rename|restart|stop|kill|send|post|"
    r"schedule|remind|calculate|compare|analy[sz]e|plan|draft|generate|"
    r"convert|fetch|download|upload|edit|set ?up|configure|do it|go ahead|"
    r"status|progress|what happened|how did it go)\b",
    re.IGNORECASE,
)
_JA_TASK_RE = re.compile(
    r"(して|やって|直して|回して|見て|調べて|書いて|作って|まとめて|要約|教えて|"
    r"消して|送って|確認|デプロイ|テスト|実行|修正|追加|変更|削除|インストール|"
    r"ビルド|翻訳|検索|計算|説明|ください|下さい|お願い|頼む|てくれ|てほしい|"
    r"て欲しい|しろ|せよ|しよう|しましょう|どうなった|どうなってる|進捗|状況|"
    r"続き|あれ|例の|さっきの|前の)"
)
# Negative cues, matched on the NFKC form of the text. They are what keeps
# work-starting turns off low with EFFORT_ROUTER_STRICT=false; in strict mode
# the lexicon gate below comes on top. Three review rounds showed these lists
# cannot be complete (bare nouns such as 明日の天気 are an open class).
# Work control: confirmations and picks, retry / undo, stop / cancel.
_GO_RE = re.compile(
    r"(それで|それやって|やっといて|やっとい|進めて|お願い|おねがい|もう一回|もう一度|"
    r"もう1回|もっかい|再度|やり直|ロールバック|キャンセル|やめて|中止|止めて|"
    r"終わらせて|前者|後者|\d+\s*(番|つ目)|[一二三四五]つ目|[A-Ca-c1-9]\s*案|案\s*[A-Ca-c1-9])"
    r"|\b(go ahead|do that|do it|(first|second|third|fourth|last|other) "
    r"(one|option|choice|approach|plan)|option [a-c1-9]|plan [a-c1-9]|"
    r"revert|rollback|undo|retry|redo|again|cancel|abort)\b",
    re.IGNORECASE,
)
# Operational / diagnostic / liveness questions: answering them means looking
# at logs, code or the running bot.
_OPS_RE = re.compile(
    r"(ログ|本番|反映|デプロイ|エラー|バグ|原因|遅い|遅く|遅すぎ|落ち|(?<![正素])直|"
    r"動かな|動かん|動い|止ま|死ん|壊れ|おかしい|変だ|変な|つながら|繋がら|治っ|"
    r"何が起き|何があっ|リスタート|再起動|デッドロック|なんで(?!も)|なぜ|どうして)"
    r"|\b(errors?|bugs?|logs?|slow(er)?|deadlock(s|ed)?|crash(es|ed)?|"
    r"fail(s|ed|ing)?|broken|why|stuck|hung|hang(s|ing)?|time ?outs?|timed out|"
    r"how come|went wrong|not working|(does|is)n['’]?t work(ing)?|does not work)\b",
    re.IGNORECASE,
)
# Requests and lookups (each answer needs a tool or a fresh fact).
_LOOKUP_RE = re.compile(
    r"(まとめ|天気|何時|メモ|予定|ビットコイン|仮想通貨|株価|為替|ドル円|相場|値段|いくら)"
    r"|\b(pls|plz|tl;?dr|bitcoin|btc|weather)\b",
    re.IGNORECASE,
)
# Memory verbs: the turn would write or delete memories.
_MEMORY_RE = re.compile(
    r"(忘れて|忘れとい|消して|覚えて|覚えとい)|\b(forget|remember)\b", re.IGNORECASE,
)
# Generic guards: any question, any request form.
_QUESTION_RE = re.compile(
    r"([?？]|何|なに|いつ|どこ|誰|どれ|どう)"
    r"|\b(what|when|where|who|which|how|why)\b",
    re.IGNORECASE,
)
_REQUEST_FORM_RE = re.compile(
    r"(て$|てくれ|ください|下さい|といて|とって|して|おねがい|お願い)|\bplease\b",
    re.IGNORECASE,
)
# Bare demonstratives / fillers ("それ", "ん", "うーん、それ"): a pointer at
# something earlier, so a reply to it.
_FRAGMENT_RE = re.compile(
    r"(う*ん|それ|これ|あれ|そこ|ここ|あそこ|その|この|あの|"
    r"そっち|こっち|あっち|どれ|どっち)+"
)

# EFFORT_ROUTER_STRICT (default): a turn routes low only when it consists of
# nothing but these chit-chat words (greetings, thanks / apologies,
# acknowledgements, reactions and feelings) after dropping whitespace,
# punctuation, emoji, tildes, trailing long-vowel marks and sentence-final
# particles. A long-vowel mark inside a word is part of the word: dropping it
# would turn "マージ" (merge) into "マジ".
# Any word not listed fails safe to the configured effort. Go-ahead words
# (やって, 進めて, いいよ, sure, go ...) are deliberately absent; bare acks
# ("はい", "ok") stay blocked by the continuation check, and an ack after a
# proposal by the previous-turn check.
_CHAT_LEXICON = (
    # greetings
    "おはよう", "おはようございます", "おは", "こんにちは", "こんちは", "こんばんは",
    "おやすみ", "おやすみなさい", "ただいま", "おかえり", "おかえりなさい",
    "いってきます", "いってらっしゃい", "はじめまして",
    "hello", "hi", "hey", "yo", "morning", "good", "night", "evening", "gm", "gn",
    # thanks / apologies
    "ありがとう", "ありがと", "ありがとうございます", "サンキュー", "さんきゅ", "感謝",
    "ごめん", "ごめんなさい", "すまん", "すみません",
    "thanks", "thank", "you", "thx", "ty", "sorry",
    # acknowledgements (not go-ahead words)
    "なるほど", "了解", "りょ", "りょうかい", "おけ", "おっけー", "わかった", "分かった",
    "わかりました", "そっか", "そうか", "そうなんだ", "そうなんですね", "うん", "はい",
    "ほんと", "ほんとに", "まじ", "マジ", "へえ", "へー", "ふーん", "たしかに", "確かに",
    "ok", "okay", "yes", "yep", "yeah", "yup", "cool", "got", "it",
    # reactions / feelings
    "草", "笑", "w", "すごい", "すごーい", "すご", "すげー", "えらい", "かわいい", "可愛い", "やった",
    "やったー", "よかった", "良かった", "嬉しい", "うれしい", "楽しい", "たのしい",
    "眠い", "ねむい", "ねむ", "疲れた", "つかれた", "おつかれ", "お疲れ", "おつかれさま",
    "お疲れ様", "お疲れさま", "おつ", "乙", "最高", "天才", "はは", "あはは", "ふふ", "えへへ",
    "nice", "lol", "lmao", "haha", "hehe", "wow", "great", "awesome", "cute", "yay",
)
_CHAT_FILLERS = (
    "ね", "よ", "な", "わ", "ぞ", "ぜ", "さ", "っ", "ぁ", "ぃ", "ぅ", "ぇ", "ぉ",
    "です", "でした", "っす", "ございます", "w", "笑", "ー",
)
_ELONGATION_RE = re.compile(r"[ー〜~～]+")


def _chat_core(text: str, *, keep_long_vowel: bool = False) -> list[str]:
    """Words of ``text`` without punctuation, symbols, emoji and elongation.

    ``keep_long_vowel`` leaves "ー" in place (tildes still go): the lexicon
    gate must not read a different word after dropping it.
    """
    text = unicodedata.normalize("NFKC", text).lower()
    if not keep_long_vowel:
        text = _ELONGATION_RE.sub("", text)
    kept = "".join(
        " " if unicodedata.category(ch)[0] in "PSZC" or unicodedata.category(ch) == "Mn"
        else ch
        for ch in text
    )
    return kept.split()


def _alternation(words: tuple[str, ...]) -> str:
    # A trailing long-vowel mark is matched as a filler ("やったー" is
    # "やった" + "ー"); one inside a word ("ふーん") stays literal.
    unique = {w.rstrip("ー") or w for w in words}
    return "|".join(re.escape(w) for w in sorted(unique, key=len, reverse=True))


_CHAT_WORD_RE = re.compile(
    rf"(?:{_alternation(_CHAT_FILLERS)})*(?:{_alternation(_CHAT_LEXICON)})"
    rf"(?:{_alternation(_CHAT_LEXICON + _CHAT_FILLERS)})*"
)


def _lexicon_only(text: str) -> bool:
    words = _chat_core(text, keep_long_vowel=True)
    return bool(words) and all(_CHAT_WORD_RE.fullmatch(word) for word in words)


def _is_fragment(text: str) -> bool:
    core = "".join(_chat_core(text))
    return bool(core) and bool(_FRAGMENT_RE.fullmatch(core))


# The previous answer asked something or laid out a plan: a short reply now
# likely answers it and starts the work. Proposal words count anywhere in the
# last line; a question mark only at its end.
_PROPOSAL_RE = re.compile(
    r"(よろしいですか|ますか|ましょうか|でしょうか|どうしますか|どちら|どれ|いかが|"
    r"教えてください|[A-C]案|shall i|should i|want me to|would you like|"
    r"let me know|what do you think)",
    re.IGNORECASE,
)
_LIST_LINE_RE = re.compile(
    r"^[ \t]*(\d{1,2}\.[ \t]+\S|\d{1,2}[)）．、][ \t]*\S|[①-⑳]|[-*•][ \t]+\S|・)",
    re.MULTILINE,
)
_TAIL_STRIP_RE = re.compile(r"[\s。．.!！~〜ー♪w笑」』)）]+$")
_ACK_STRIP_RE = re.compile(r"[\s。、．，,.!！?？~〜ー♪w笑]+$")


def _is_bare_continuation(text: str) -> bool:
    core = _ACK_STRIP_RE.sub("", text.strip()).lower()
    if not core:
        return True
    return core in _ACK_WORDS or bool(_SELECTION_RE.match(core))


def effort_route_checks(
    raw_user_text: str, *, has_attachments: bool, user_id: int | None = None,
    tier: str | None = None, max_chars: int, content_chars: int | None = None,
    is_reply: bool = False, is_forward: bool = False, strict: bool = True,
) -> dict[str, bool]:
    """ADR-0079: the conditions a turn must meet for the low effort level.

    ``content_chars`` is the length of everything the users wrote that goes
    into the turn (the text plus channel-delta lines); the raw text length
    when not given. Replies and forwards never qualify. ``strict`` adds the
    ``lexicon_only`` gate: only known chit-chat words may route low.
    """
    from services.invest_kb import is_investment_query
    from services.mcp_selector import pick_mcp_servers
    from services.mem0.search import should_use_memory_llm_mode

    text = (raw_user_text or "").strip()
    norm = unicodedata.normalize("NFKC", text)
    chars = len(text) if content_chars is None else content_chars
    decision = route_request(text, has_attachments=has_attachments, auto_enabled=True)
    base_servers = set(pick_mcp_servers("", user_id=user_id))
    checks = {
        "no_attachments": not has_attachments,
        "not_reply": not is_reply,
        "not_forward": not is_forward,
        "short": chars <= max_chars,
        "no_url": not _URL_RE.search(text),
        "no_code": not _CODE_RE.search(text),
        "not_continuation": not _is_bare_continuation(text),
        "no_task_cue": not (_EN_TASK_RE.search(text) or _JA_TASK_RE.search(text)),
        "no_go_cue": not _GO_RE.search(norm),
        "no_ops_cue": not _OPS_RE.search(norm),
        "no_lookup_cue": not _LOOKUP_RE.search(norm),
        "no_memory_verb": not _MEMORY_RE.search(norm),
        "no_question": not _QUESTION_RE.search(norm),
        "no_request_form": not _REQUEST_FORM_RE.search(norm.rstrip(" 。.!！~〜ー")),
        "not_fragment": not _is_fragment(norm),
        "plain": decision.score == 0 and not decision.judgment,
        "no_mcp": set(pick_mcp_servers(text, user_id=user_id)) <= base_servers,
        "no_recall": not should_use_memory_llm_mode(text),
        "no_invest": not is_investment_query(text),
        "not_deliberate": tier != TIER_DELIBERATE,
    }
    if strict:
        checks["lexicon_only"] = _lexicon_only(text)
    return checks


def _asked_or_planned(text: str) -> bool:
    """The answer ends on a question / proposal, or contains a list."""
    if _LIST_LINE_RE.search(text):
        return True
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        return False
    last = unicodedata.normalize("NFKC", lines[-1])
    return _TAIL_STRIP_RE.sub("", last).endswith("?") or bool(_PROPOSAL_RE.search(last))


def previous_turn_plain(history: list[dict]) -> bool:
    """ADR-0079: the last replayed turn used no tools, did not pause, and
    did not end on a question, a proposal or a plan.

    Looks at the messages after the last user turn with new input (a user
    message without tool_result blocks). A tool_use / server_tool_use block or
    a checkpoint note there means the turn was working, so a follow-up may
    continue that work. An answer whose last line asks something (「？」,
    よろしいですか, "shall I", ...) or that lists numbered / bulleted lines
    invites a reply that starts the work. No previous turn counts as plain.
    """
    from services.claude_api.loop_contracts import (
        _AUTO_RESUME_NOTE,
        _CHECKPOINT_NOTE,
        AUTO_RESUME_DIRECTIVE,
    )

    notes = (
        _CHECKPOINT_NOTE, _AUTO_RESUME_NOTE,
        "⏸️ 作業をここまで保存しました", "⏳ 作業をここまで保存しました",
    )
    start = None
    for index in range(len(history) - 1, -1, -1):
        message = history[index]
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, list) and any(
            isinstance(b, dict) and b.get("type") == "tool_result" for b in content
        ):
            continue
        start = index
        break
    if start is None:
        return True
    opening = history[start].get("content")
    if isinstance(opening, str) and AUTO_RESUME_DIRECTIVE in opening:
        return False
    last_text = ""
    for message in history[start + 1:]:
        if message.get("role") != "assistant":
            continue
        content = message.get("content")
        blocks = content if isinstance(content, list) else [{"type": "text", "text": content}]
        for block in blocks:
            if not isinstance(block, dict):
                continue
            if block.get("type") in ("tool_use", "server_tool_use"):
                return False
            text = block.get("text")
            if isinstance(text, str) and any(note in text for note in notes):
                return False
            if block.get("type") == "text" and isinstance(text, str) and text.strip():
                if _LIST_LINE_RE.search(text):
                    return False
                last_text = text
    return not _asked_or_planned(last_text)


async def decide_tier(
    raw_user_text: str, *, has_attachments: bool = False,
    auto_enabled: bool = True,
    preferences: ResponsePreferences | Mapping[str, object] | None = None,
) -> RouteDecision:
    """判定の呼び出し口（最初から async — 将来の LLM 分類差し替えのため）。"""
    decision = route_request(
        raw_user_text, has_attachments=has_attachments,
        auto_enabled=auto_enabled,
        preferences=preferences,
    )
    log.info(
        "delib_router tier=%s score=%.1f judgment=%s reason=%s auto=%s",
        decision.tier, decision.score, decision.judgment, decision.reason,
        auto_enabled,
    )
    return decision
