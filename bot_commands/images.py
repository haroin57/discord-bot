"""Admin-only image-ledger maintenance commands (#107, ADR-0058)."""

from __future__ import annotations

import asyncio
import re

import discord
from discord import app_commands

from bot_commands._deps import CommandDeps
from bot_commands.guards import require_admin_channel
from bot_commands.responses import InteractionResponse
from services import image_ledger

# Discord snowflakes are 17-20 decimal digits; anything else is a sha prefix.
_SNOWFLAKE_RE = re.compile(r"^\d{17,20}$")


def parse_target(target: str) -> dict:
    """``message_id`` for a snowflake, else ``sha`` (``img#`` prefix ok)."""
    value = (target or "").strip()
    if _SNOWFLAKE_RE.match(value):
        return {"message_id": int(value)}
    return {"sha": value}


def register(tree: app_commands.CommandTree, deps: CommandDeps) -> None:
    @tree.command(
        name="imgdelete",
        description="このチャンネルの画像台帳から画像を削除する (admin only)",
    )
    @app_commands.describe(target="img#xxxxxxxx / sha256 / メッセージID")
    async def imgdelete_cmd(interaction: discord.Interaction, target: str):
        response = InteractionResponse(interaction)
        context = await require_admin_channel(response, interaction, deps.is_admin)
        if context is None:
            return
        await response.defer(ephemeral=True)
        try:
            removed = await asyncio.to_thread(
                image_ledger.delete_images,
                context.channel_id,
                **parse_target(target),
            )
        except ValueError as exc:
            await response.send(f"削除できませんでした: {exc}", ephemeral=True)
            return
        if not removed:
            await response.send("該当する画像はこのチャンネルの台帳にありません。", ephemeral=True)
            return
        await response.send(f"画像台帳から {removed} 件削除しました。", ephemeral=True)
