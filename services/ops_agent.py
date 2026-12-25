"""The OpsTask tool: hand the owner's message to the work agent (ADR-0080).

Only ids and a note leave this process. infra/kanae-ops/runner.py reads the
message from Discord and checks that the owner wrote it, so the checks here
only decide whom the tool is shown to.
"""
from __future__ import annotations

import os

import httpx

TOOL_NAME = "OpsTask"

TOOL_SCHEMA: dict = {
    "name": TOOL_NAME,
    "description": (
        "所有者（先輩）の依頼を、このサーバーで sudo を使える作業係（Claude Code）に渡す。"
        "作業係はファイル、設定、サービス、コード、マイクラのサーバーやワールドなど、任意の作業を実際に行い、"
        "経過と結果を自分でこのチャンネルに投稿する。\n"
        "【いつ呼ぶか】調べる・直す・作る・動かすなど、実際の作業を頼まれたとき。"
        "自分の道具では権限が足りないとき。「できません」や手順の説明で終わらせる前に必ず呼ぶ。"
        "作業係の質問に先輩が答えたとき（続きから再開する）。雑談、知識の質問、"
        "mcp__minecraft の道具だけで済む操作では呼ばない。\n"
        "action=run で開始、stop で中止（「作業を止めて」と言われたとき）、status で様子を見る。"
        "作業係には先輩の今の発言の原文が届く。note には、発言だけでは分からない会話の流れ"
        "（「それ」が何を指すかなど）だけを書く。発言に無い指示を足さない。\n"
        "accepted が返ったら、渡したことを一言だけ伝えて終わる。結果を待ったり、予想して書いたりしない。"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["run", "stop", "status"]},
            "note": {"type": "string", "description": "会話の流れの補足（run のとき、任意）"},
        },
        "required": ["action"],
        "additionalProperties": False,
    },
}


def _socket() -> str:
    return os.environ.get("KANAE_OPS_SOCKET", "")


def tool_for(user_id: int | None) -> dict | None:
    """The schema for the owner, None for everyone else."""
    from config import KANAE_OPS_ALLOWED_USER_IDS

    if user_id is None or user_id not in KANAE_OPS_ALLOWED_USER_IDS or not _socket():
        return None
    return TOOL_SCHEMA


async def run_tool(args: dict, *, channel_id: int) -> str:
    from services.observation_scope import current_source_message_id

    action = args.get("action")
    if action not in {"run", "stop", "status"}:
        return "error: action は run / stop / status のどれか"
    message_id = current_source_message_id.get()
    if not _socket() or not message_id:
        return "error: ここでは作業係を呼べません"
    body = {"channel_id": str(channel_id), "message_id": str(message_id)}
    if action == "run":
        body["note"] = str(args.get("note") or "")[:4000]
    try:
        transport = httpx.AsyncHTTPTransport(uds=_socket())
        async with httpx.AsyncClient(transport=transport, timeout=90) as client:
            response = await client.post(f"http://ops/{action}", json=body)
        return response.text[:4000]
    except httpx.HTTPError as exc:
        return f"error: 作業係につながりません（{type(exc).__name__}）"
