"""Client of the Minecraft control gate (infra/minecraft-gate, ADR-0079).

The model's tool server only gets the call token. The approve token stays in
this process: ``handle_approval`` runs before the model sees the message, so a
pending action can only start from a Discord message the owner typed.
"""
from __future__ import annotations

import logging
import os
import re
import unicodedata

import httpx

log = logging.getLogger(__name__)

# "実行 1234" and nothing else. Full-width digits and spaces are normalized.
_APPROVAL_RE = re.compile(r"実行\s*([0-9]{4})[。.]?")
DISCORD_LIMIT = 1900


def parse_approval(text: str) -> str | None:
    match = _APPROVAL_RE.fullmatch(unicodedata.normalize("NFKC", text or "").strip())
    return match[1] if match else None


async def gate_request(
    path: str, body: dict, *, socket_path: str, token: str, timeout_s: float = 60.0,
) -> dict:
    transport = httpx.AsyncHTTPTransport(uds=socket_path)
    async with httpx.AsyncClient(transport=transport, timeout=timeout_s) as client:
        response = await client.post(
            f"http://gate{path}", json=body, headers={"Authorization": f"Bearer {token}"},
        )
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    if response.status_code != 200:
        raise RuntimeError(payload.get("error") or f"gate HTTP {response.status_code}")
    return payload


def _format(result: dict) -> str:
    if result.get("status") != "done":
        return f"実行していません。{result.get('error', '')}"
    output = "\n".join(str(line) for line in result.get("output") or []) or "（出力なし）"
    output = output.replace("```", "'''")
    head = f"実行しました: {result.get('preview', '')}\n"
    room = DISCORD_LIMIT - len(head) - 8
    return f"{head[:DISCORD_LIMIT - 200]}```\n{output[:max(room, 100)]}\n```"


async def handle_approval(text: str, user_id: int) -> str | None:
    """Run a pending action. None means "not an approval": handle it normally."""
    code = parse_approval(text)
    if code is None:
        return None
    from config import MINECRAFT_ALLOWED_USER_IDS, MINECRAFT_GATE_SOCKET

    token = os.environ.get("MINECRAFT_GATE_APPROVE_TOKEN", "")
    if user_id not in MINECRAFT_ALLOWED_USER_IDS or not token:
        return None
    try:
        # A restart waits until the server accepts players again.
        result = await gate_request("/approve", {"code": code}, socket_path=MINECRAFT_GATE_SOCKET,
                                    token=token, timeout_s=300.0)
    except Exception as exc:
        log.warning("minecraft approval failed: %s", type(exc).__name__)
        return f"マイクラの窓口でうまくいきませんでした: {str(exc)[:300] or type(exc).__name__}"
    return _format(result)
