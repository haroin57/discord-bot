"""/compact /clear /context — チャンネル会話コンテキストの操作コマンド."""

from __future__ import annotations

import logging
import os

import discord
from discord import app_commands

from services.session import clear_channel_context, get_session

from bot_commands._deps import CommandDeps
from bot_commands.guards import require_admin_channel
from bot_commands.responses import InteractionResponse
from bot_commands.state import state_from_deps

log = logging.getLogger(__name__)


def register(tree: app_commands.CommandTree, deps: CommandDeps) -> None:
    @tree.command(
        name="compact",
        description="このチャンネルの会話履歴を手動で圧縮する (admin only)",
    )
    @app_commands.describe(
        focus="要約で特に残したい観点（任意・free-codeの /compact <指示> と同じ）"
    )
    async def compact_cmd(interaction: discord.Interaction, focus: str | None = None):
        if not deps.is_admin(interaction.user):
            await interaction.response.send_message("admin only", ephemeral=True)
            return
        channel_id = interaction.channel_id
        if channel_id is None:
            await interaction.response.send_message(
                "チャンネル外では使えません", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        try:
            # 遅延 import: startup 時の循環 import (bot ← claude_api ← bot) を避ける。
            from services.claude_api.client_factory import make_api_client
            from services.claude_api.compaction import compact_channel_history

            api_client = await make_api_client(restricted=False)
            # 圧縮前の観測トークン（直近ターンの入力側合計）を CLI 風出力に添える。
            _sess = get_session(channel_id, interaction.user.id)
            _usage = getattr(_sess, "last_usage", None) if _sess else None
            before_tok = 0
            if _usage:
                before_tok = (
                    int(_usage.get("input_tokens", 0) or 0)
                    + int(_usage.get("cache_read_input_tokens", 0) or 0)
                    + int(_usage.get("cache_creation_input_tokens", 0) or 0)
                )
            result = await compact_channel_history(
                channel_id,
                api_client,
                force=True,
                custom_instructions=focus,  # free-code: focus instructions
                auto_continue=False,  # 手動は自己継続文言を付けない
            )
        except Exception as exc:
            await interaction.followup.send(
                f"圧縮に失敗しました: {exc}", ephemeral=True
            )
            return
        if result:
            tok_line = (
                f"- 圧縮前の直近文脈: ~{before_tok:,} tok\n" if before_tok else ""
            )
            await interaction.followup.send(
                "🗜️ **会話履歴を圧縮しました**（次ターンから反映）\n"
                f"{tok_line}"
                f"- 畳んだターン: **{result.summarized_rows}** → 要約1件 ＋ verbatim "
                f"{result.kept_rows}件保持\n"
                f"- 文字数: {result.source_chars:,} → {result.retained_chars:,} "
                f"(**-{100 - result.compression_pct:.1f}%** / ~-{result.reclaimed_chars:,}字)\n"
                f"- 所要 {result.duration_ms / 1000:.1f}s",
                ephemeral=True,
            )
        else:
            await interaction.followup.send(
                "圧縮は実行されませんでした（無効 / circuit breaker 開放 / 対象が小さい / 閾値未満 等）",
                ephemeral=True,
            )

    @tree.command(
        name="clear",
        description="このチャンネルの会話履歴とセッションをクリアする (admin only)",
    )
    async def clear_cmd(interaction: discord.Interaction):
        response = InteractionResponse(interaction)
        context = await require_admin_channel(response, interaction, deps.is_admin)
        if context is None:
            return
        await response.defer(ephemeral=True)
        try:
            report = clear_channel_context(context.channel_id)
            from services.codex_app_server.manager import clear_codex_channel

            codex_dropped = await clear_codex_channel(context.channel_id)
            skills_dropped = state_from_deps(deps).clear_channel_skills(
                context.channel_id
            )
        except Exception as exc:
            log.exception("/clear failed for ch=%s", context.channel_id)
            await response.send(
                f"クリアに失敗しました: {exc}",
                ephemeral=True,
            )
            return
        parts = ["✅ このチャンネルの会話コンテキストをクリアしました。"]
        if report["archived_path"]:
            parts.append(
                f"-# 履歴 {report['bytes']:,} bytes を "
                f"`{os.path.basename(report['archived_path'])}` にアーカイブ済み（監査用に保持）"
            )
        else:
            parts.append("-# 履歴ファイルは無かったのでスキップ")
        parts.append(f"-# in-memory session {report['sessions_dropped']} 件を破棄")
        parts.append(f"-# Codex thread mapping {codex_dropped} 件を破棄")
        parts.append(f"-# active skill {skills_dropped} 件を解除")
        parts.append("-# 次のメッセージから完全にフレッシュな会話が始まります。")
        await response.send("\n".join(parts), ephemeral=True)

    @tree.command(
        name="context",
        description="このチャンネルでの直近トークン使用量と圧縮余裕を表示する (admin only)",
    )
    async def context_cmd(interaction: discord.Interaction):
        if not deps.is_admin(interaction.user):
            await interaction.response.send_message("admin only", ephemeral=True)
            return
        cid = interaction.channel_id
        uid = interaction.user.id
        if cid is not None:
            from services.provider_router import PROVIDER_CODEX, resolve_provider

            key = (cid, uid)
            state = state_from_deps(deps)
            provider = resolve_provider(
                explicit=state.provider(key),
                model=state.model(key),
                restricted=False,
            )
            if provider == PROVIDER_CODEX:
                from services.codex_app_server.manager import get_manager

                state = get_manager().context(cid, uid)
                if not state:
                    await interaction.response.send_message(
                        "このチャンネル × あなたのCodex threadはまだありません",
                        ephemeral=True,
                    )
                    return
                usage = state.get("token_usage_last") or {}
                total = state.get("token_usage_total") or {}
                window = int(state.get("model_context_window") or 0)

                def _number(payload, *names):
                    for name in names:
                        value = payload.get(name)
                        if isinstance(value, (int, float)):
                            return int(value)
                    return 0

                inp = _number(usage, "inputTokens", "input_tokens")
                cached = _number(
                    usage,
                    "cachedInputTokens",
                    "cached_input_tokens",
                    "cache_read_input_tokens",
                )
                out = _number(usage, "outputTokens", "output_tokens")
                total_tokens = _number(total, "totalTokens", "total_tokens")
                thread_id = str(state.get("thread_id") or "")
                msg = (
                    "**Codex app-server context**\n"
                    f"- model: `{state.get('model') or '?'}`\n"
                    f"- provider: `{state.get('model_provider') or '?'}`\n"
                    f"- thread: `{thread_id[:12]}`\n"
                    f"- last input/cache/output: {inp:,} / {cached:,} / {out:,}\n"
                    f"- cumulative tokens: {total_tokens:,}\n"
                    f"- context window: {window:,}\n"
                    f"- native compaction observed: {bool(state.get('compacted'))}"
                )
                await interaction.response.send_message(msg, ephemeral=True)
                return
        info = get_session(cid, uid) if cid is not None else None
        usage = getattr(info, "last_usage", None) if info else None
        if not usage:
            await interaction.response.send_message(
                "このチャンネル × あなたの組み合わせでは、まだ usage を観測していません",
                ephemeral=True,
            )
            return
        inp = int(usage.get("input_tokens", 0) or 0)
        cr = int(usage.get("cache_read_input_tokens", 0) or 0)
        cc = int(usage.get("cache_creation_input_tokens", 0) or 0)
        out = int(usage.get("output_tokens", 0) or 0)
        total_in = inp + cr + cc
        # 境界圧縮が実際に発火する閾値までの余裕（entry.py の gate と同じ関数）。
        from services.claude_api.compaction import compact_threshold_tokens

        threshold = compact_threshold_tokens()
        head = max(0, threshold - total_in)
        msg = (
            f"**直近ターンの usage**\n"
            f"- input: {inp:,}\n"
            f"- cache_read: {cr:,}\n"
            f"- cache_creation: {cc:,}\n"
            f"- output: {out:,}\n"
            f"\n"
            f"**圧縮トリガーまでの余裕**\n"
            f"- 入力側合計: {total_in:,} / 閾値 {threshold:,}\n"
            f"- 残り {head:,} トークン"
        )
        await interaction.response.send_message(msg, ephemeral=True)
