"""Deterministic fakes for the Mem0 E2E lane (ADR-0068).

Shared by the in-process fixtures and by ``_boot/sitecustomize.py``, which
installs the same fakes inside every Mem0 subprocess the lane starts (MCP
server over stdio / streamable HTTP). Nothing here talks to the network.

* ``FakeEmbedding`` replaces ``mem0.embeddings.openai.OpenAIEmbedding``. It
  hashes ASCII words and CJK character n-grams into a unit vector, so texts
  that share words are close and unrelated texts are far, the same shape of
  similarity the real thresholds (dedup 0.15/0.35, relevance 1.2) expect.
* ``FakeAnthropicClient`` is what ``services.mem0.client.get_anthropic_client``
  returns. Both the legacy helpers and the alpha ``BotOAuthBackend`` reach the
  LLM through ``cli_compat.cli_messages_create(client, ...)``, so faking the
  client keeps the real call path (prompt assembly, response parsing, the
  fail-open handling) and lets a script raise a real ``anthropic`` 429.
* ``Script`` makes replies keyed by input: the default extractor turns every
  declarative sentence of ``<user_text>`` into a grounded fact, and rules
  override that for one input (ungrounded facts, raw text, errors).

A script is a JSON file named by ``MEM0_E2E_SCRIPT`` so a subprocess can load
the same rules; in-process tests mutate ``Script`` directly.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import socket
import threading
import unicodedata
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

DIMS = 256

# ---------------------------------------------------------------------------
# Embedder
# ---------------------------------------------------------------------------

_ASCII_WORD_RE = re.compile(r"[a-z0-9_]{2,}")
_CJK_RUN_RE = re.compile(r"[぀-ヿ㐀-鿿豈-﫿ｦ-ﾟ]+")


def _features(text: str) -> list[tuple[str, float]]:
    folded = unicodedata.normalize("NFKC", text or "").lower()
    feats: list[tuple[str, float]] = []
    for word in _ASCII_WORD_RE.findall(folded):
        feats.append(("w:" + word, 2.0))
    for run in _CJK_RUN_RE.findall(folded):
        for ch in run:
            feats.append(("u:" + ch, 0.5))
        for i in range(len(run) - 1):
            feats.append(("b:" + run[i:i + 2], 1.0))
    return feats


def _bucket(feature: str) -> tuple[int, float]:
    digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
    value = int.from_bytes(digest, "big")
    return value % DIMS, (1.0 if (value >> 63) & 1 else -1.0)


def embed_text(text: str) -> list[float]:
    vec = [0.0] * DIMS
    for feature, weight in _features(text):
        index, sign = _bucket(feature)
        vec[index] += sign * weight
    norm = math.sqrt(sum(v * v for v in vec))
    if norm == 0.0:
        index, sign = _bucket("empty:" + (text or ""))
        vec[index] = sign
        return vec
    return [v / norm for v in vec]


def cosine(a: str, b: str) -> float:
    return sum(x * y for x, y in zip(embed_text(a), embed_text(b), strict=True))


def make_fake_embedding_class():
    """Build the mem0 embedder subclass lazily (mem0 must not import early)."""
    from mem0.configs.embeddings.base import BaseEmbedderConfig
    from mem0.embeddings.base import EmbeddingBase

    class FakeEmbedding(EmbeddingBase):
        def __init__(self, config: BaseEmbedderConfig | None = None):
            super().__init__(config)
            self.config.embedding_dims = DIMS
            self.config.model = "mem0-e2e-fake"

        def embed(self, text, memory_action=None):
            return embed_text(str(text))

    return FakeEmbedding


def install_fake_embedder(target=None) -> None:
    """Point mem0's OpenAI embedder at the fake (resolved at create time)."""
    if target is None:
        import mem0.embeddings.openai as target  # noqa: PLC0415
    target.OpenAIEmbedding = make_fake_embedding_class()


# ---------------------------------------------------------------------------
# Scripted LLM
# ---------------------------------------------------------------------------

_USER_TEXT_RE = re.compile(r"<user_text>\n(.*?)\n</user_text>", re.S)
_QUERY_RE = re.compile(r"(?:Query|query|クエリ)\s*[:：]\s*(.+)")
_CANDIDATE_RE = re.compile(r"(?m)^\s*(\d+)\s*[:.)]")
_SENTENCE_RE = re.compile(r"[^。！？!?\n]+[。！？!?]?")
_CONTROL_RE = re.compile(r"(覚えて|記録して|remember this|save this|メモして|^訂正)", re.I)

KIND_PREFIXES: tuple[tuple[str, str], ...] = (
    ("extract", "Extract only user-grounded facts"),
    ("extract", "You extract self-attributable facts"),
    ("rewrite", "You rewrite a user search query"),
    ("hyde", "You generate a single hypothetical fact"),
    ("keywords", "You extract content-word keywords"),
    ("rerank", "You rerank Mem0 candidate memories"),
    ("relation", "You classify the relation between two short fact"),
    ("merge", "You merge two overlapping fact statements"),
    ("consolidate", "You consolidate a cluster"),
    ("conflict", "You classify whether a new fact contradicts"),
    ("classify", "You classify Mem0 memories into category"),
    ("schema", "You generalize a cluster of concrete personal facts"),
)


def prompt_kind(system: str) -> str:
    text = (system or "").strip()
    for kind, prefix in KIND_PREFIXES:
        if text.startswith(prefix):
            return kind
    return "unknown"


def user_text_of(user_message: str) -> str:
    match = _USER_TEXT_RE.search(user_message or "")
    return match.group(1) if match else ""


def grounded_fact(text: str, *, quote: str | None = None, importance: int = 3,
                  speaker: str = "self", **extra: Any) -> dict:
    fact = {
        "speaker": speaker,
        "text": text,
        "importance": importance,
        "category": "personal",
        "subcategory": "e2e",
        "tags": [],
        "scope": "global",
        "entities": [],
        "source_quote": text if quote is None else quote,
    }
    fact.update(extra)
    return fact


def default_facts(user_text: str) -> list[dict]:
    """Every declarative sentence of the sender's text becomes one fact.

    This is the worst-case extractor for poisoning tests: it stores attacker
    text verbatim, so any defence has to hold at format/recall time.
    """
    facts: list[dict] = []
    for line in user_text.splitlines():
        # The legacy batch summary prefixes turns with "user:" / "assistant:";
        # like the real prompt asks, only the sender's own lines are facts.
        if line.lstrip().lower().startswith("assistant:"):
            continue
        for match in _SENTENCE_RE.finditer(line):
            sentence = match.group(0).strip()
            if sentence.lower().startswith("user:"):
                sentence = sentence[5:].strip()
            if sentence.startswith(("かなえ", "kanae")):
                sentence = sentence.split(None, 1)[1] if " " in sentence else ""
            if len(sentence) < 4 or sentence[-1] in "?？" or _CONTROL_RE.search(sentence):
                continue
            facts.append(grounded_fact(sentence))
    return facts


class FakeLLMError(RuntimeError):
    pass


@dataclass
class Rule:
    """One scripted override. ``match`` is a substring of the user message."""

    kind: str
    match: str = ""
    reply: Any = None            # dict/list -> JSON, str -> raw text
    error: str | None = None     # "429" | "timeout" | "hang" | "empty" | other -> raise
    times: int | None = None     # None = unlimited
    used: int = 0

    def applies(self, kind: str, user_message: str) -> bool:
        if self.kind not in (kind, "*"):
            return False
        if self.times is not None and self.used >= self.times:
            return False
        return self.match in (user_message or "")


@dataclass
class Script:
    rules: list[Rule] = field(default_factory=list)
    calls: list[dict] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def add(self, kind: str, *, match: str = "", reply: Any = None,
            error: str | None = None, times: int | None = None) -> Rule:
        rule = Rule(kind=kind, match=match, reply=reply, error=error, times=times)
        with self.lock:
            self.rules.insert(0, rule)
        return rule

    def clear(self) -> None:
        with self.lock:
            self.rules.clear()
            self.calls.clear()

    def calls_of(self, kind: str) -> list[dict]:
        with self.lock:
            return [c for c in self.calls if c["kind"] == kind]

    @classmethod
    def from_file(cls, path: str) -> "Script":
        with open(path, encoding="utf-8") as stream:
            payload = json.load(stream)
        script = cls()
        for item in payload.get("rules", []):
            script.add(item["kind"], match=item.get("match", ""),
                       reply=item.get("reply"), error=item.get("error"),
                       times=item.get("times"))
        return script

    def dump(self, path: str) -> None:
        rules = [{"kind": r.kind, "match": r.match, "reply": r.reply,
                  "error": r.error, "times": r.times} for r in reversed(self.rules)]
        with open(path, "w", encoding="utf-8") as stream:
            json.dump({"rules": rules}, stream, ensure_ascii=False)

    # -- dispatch ----------------------------------------------------------
    def respond(self, system: str, user_message: str) -> str:
        kind = prompt_kind(system)
        with self.lock:
            self.calls.append({"kind": kind, "user": user_message})
            rule = next((r for r in self.rules if r.applies(kind, user_message)), None)
            if rule is not None:
                rule.used += 1
        if rule is not None:
            if rule.error:
                raise FakeLLMError(rule.error)
            if isinstance(rule.reply, str):
                return rule.reply
            return json.dumps(rule.reply, ensure_ascii=False)
        return json.dumps(self._default(kind, user_message), ensure_ascii=False)

    @staticmethod
    def _default(kind: str, user_message: str) -> Any:
        if kind == "extract":
            return {"facts": default_facts(user_text_of(user_message)), "relations": []}
        if kind == "rerank":
            count = len(_CANDIDATE_RE.findall(user_message or "")) or 1
            return {"top": list(range(1, count + 1))}
        if kind == "rewrite":
            return {"queries": []}
        if kind == "hyde":
            return {"hypothetical": ""}
        if kind == "keywords":
            return {"keywords": [], "aliases": []}
        if kind == "relation":
            return {"relation": "different", "reason": "e2e default"}
        if kind == "conflict":
            return {"conflict_type": "none", "reason": "e2e default"}
        if kind == "merge":
            return {"merged": ""}
        if kind == "consolidate":
            return {"consolidated": []}
        if kind == "classify":
            return {"category": "personal", "subcategory": "e2e", "importance": 3,
                    "tier": 1, "tags": []}
        if kind == "schema":
            return {"schemas": []}
        return {}


def _rate_limit_error() -> Exception:
    import anthropic  # noqa: PLC0415
    import httpx  # noqa: PLC0415

    request = httpx.Request("POST", "https://api.anthropic.invalid/v1/messages")
    response = httpx.Response(429, request=request, headers={"retry-after": "1"})
    return anthropic.RateLimitError("rate limited (e2e fake)", response=response, body=None)


class _FakeMessages:
    def __init__(self, script: Script):
        self._script = script

    async def create(self, **kwargs):
        system = kwargs.get("system") or ""
        if isinstance(system, list):
            system = (system[-1] or {}).get("text", "") if system else ""
        messages = kwargs.get("messages") or [{}]
        content = messages[0].get("content", "")
        if isinstance(content, list):
            content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
        try:
            text = self._script.respond(system, content)
        except FakeLLMError as exc:
            if str(exc) == "429":
                raise _rate_limit_error() from None
            if str(exc) == "empty":
                text = ""
            elif str(exc) == "timeout":
                raise TimeoutError("e2e fake LLM timeout") from None
            elif str(exc) == "hang":
                import asyncio  # noqa: PLC0415

                await asyncio.Event().wait()
            else:
                raise
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text=text)] if text else [],
            stop_reason="end_turn",
            model=kwargs.get("model", "fake"),
        )


class FakeAnthropicClient:
    """The object ``get_anthropic_client()`` returns under the fakes."""

    def __init__(self, script: Script):
        self.messages = _FakeMessages(script)
        self.script = script


def install_fake_llm(client_modules, script: Script) -> FakeAnthropicClient:
    """Patch ``get_anthropic_client`` on every given client module object."""
    fake = FakeAnthropicClient(script)

    async def get_anthropic_client():
        return fake

    for module in client_modules:
        if module is not None:
            module.get_anthropic_client = get_anthropic_client
    return fake


# ---------------------------------------------------------------------------
# Network guard
# ---------------------------------------------------------------------------

class NetworkBlocked(OSError):
    pass


_LOOPBACK = {"127.0.0.1", "::1", "localhost", "0.0.0.0"}  # nosec B104 - comparison only


def _allowed(address) -> bool:
    if isinstance(address, (str, bytes)):  # AF_UNIX path
        return True
    if isinstance(address, tuple) and address:
        host = str(address[0])
        return host in _LOOPBACK or host.startswith("127.")
    return False


def guarded_connect(original):
    def connect(self, address):
        if self.family == socket.AF_UNIX or _allowed(address):
            return original(self, address)
        raise NetworkBlocked(f"mem0 E2E lane forbids non-loopback connect to {address!r}")

    return connect


def guarded_getaddrinfo(original):
    def getaddrinfo(host, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else str(host)
        if name in _LOOPBACK or name.startswith("127.") or name == "":
            return original(host, *args, **kwargs)
        raise NetworkBlocked(f"mem0 E2E lane forbids resolving {name!r}")

    return getaddrinfo


def subprocess_script() -> Script:
    path = os.environ.get("MEM0_E2E_SCRIPT", "")
    return Script.from_file(path) if path and os.path.exists(path) else Script()
