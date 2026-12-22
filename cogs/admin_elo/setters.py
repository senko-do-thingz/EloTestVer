"""Stat setter commands (Elo, wins, losses, monthly games, full stats) - admin only.

Every setter accepts either a Discord mention (<@user>) or a raw numeric
Discord user ID, so separate ``*_id`` commands are no longer needed (legacy
names like ``set_eid``, ``set_wid``, ``set_lid``, ``set_gid`` are preserved as
prefix aliases for backwards compatibility).
"""

from __future__ import annotations

import asyncio

import discord
from discord import app_commands
from discord.ext import commands

from config import NO_EMOJI, PRIVATE_GUILD_ID, YES_EMOJI
from db.elo_db import db_connection
from db.server_control_db import get_server_state, resolve_canonical_guild_id
from utils import is_admin, sync_league_roles_for_group
from utils.guards import parse_user_id
from utils.lb_cache import (
    invalidate as lb_cache_invalidate,
    schedule_rebuild as lb_cache_rebuild,
)
from .base import AdminEloBaseCog


class AdminEloSettersCog(AdminEloBaseCog):
    """Commands: set_e, set_w, set_l, set_g, set_stats (all accept @mention or Discord ID)."""

    async def _resolve_registered_player(
        self, ctx: commands.Context, player: str
    ) -> tuple[int, str, int, int] | None:
        """Parse ``player`` (@mention or Discord ID) and look up their DB row.

        Returns ``(user_id, name, games_won, games_lost)`` or ``None`` after
        sending an error embed.
        """
        user_id = parse_user_id(player)
        if user_id is None:
            await ctx.send(
                embed=discord.Embed(
                    title="Invalid Player",
                    description="Please provide a valid `@player` mention or numeric Discord user ID.",
                    color=discord.Color.red(),
                )
            )
            return None

        with db_connection(ctx.guild.id) as (conn, cursor):
            cursor.execute(
                "SELECT name, games_won, games_lost FROM players WHERE id=?",
                (str(user_id),),
            )
            row = cursor.fetchone()

        if not row:
            await ctx.send(
                embed=discord.Embed(
                    title="Player Not Found",
                    description=f"No registered player found for `{player}` (`{user_id}`).",
                    color=discord.Color.red(),
                )
            )
            return None

        return user_id, row[0], row[1], row[2]

    async def _confirm_and_apply_single_stat(
        self,
        ctx: commands.Context,
        *,
        user_id: int,
        player_name: str,
        column: str,
        value: int,
        confirm_title: str,
        confirm_desc: str,
        updated_title: str,
        updated_desc: str,
        cancel_desc: str,
        timeout_desc: str,
    ) -> None:
        embed = discord.Embed(
            title=confirm_title,
            description=(
                f"{confirm_desc}\n"
                f"React with {YES_EMOJI} to confirm or {NO_EMOJI} to cancel within 5 minutes."
            ),
            color=discord.Color.orange(),
        )
        locked_cid = resolve_canonical_guild_id(ctx.guild.id)
        message = await ctx.send(embed=embed)
        await message.add_reaction(YES_EMOJI)
        await message.add_reaction(NO_EMOJI)

        def check(reaction, user):
            return (
                user == ctx.author
                and str(reaction.emoji) in [YES_EMOJI, NO_EMOJI]
                and reaction.message.id == message.id
            )

        try:
            reaction, _ = await self.bot.wait_for(
                "reaction_add", timeout=300.0, check=check
            )
            if str(reaction.emoji) == YES_EMOJI:
                state_now = get_server_state(ctx.guild.id)
                if ctx.guild.id != PRIVATE_GUILD_ID and state_now is not None and not bool(state_now["is_active"]):
                    result_embed = discord.Embed(
                        title="Operation Aborted",
                        description="EloBot was shut down on this server while waiting for confirmation. No changes were applied.",
                        color=discord.Color.orange(),
                    )
                elif resolve_canonical_guild_id(ctx.guild.id) != locked_cid:
                    result_embed = discord.Embed(
                        title="Operation Aborted",
                        description="This server's group membership changed while waiting for confirmation. No changes were applied.",
                        color=discord.Color.red(),
                    )
                else:
                    missing_player = False
                    with db_connection(locked_cid) as (conn, cursor):
                        cursor.execute(
                            "SELECT elo, games_won, games_lost FROM players WHERE id=?",
                            (str(user_id),),
                        )
                        before = cursor.fetchone()
                        if before is None:
                            missing_player = True
                        else:
                            old_elo, old_w, old_l = int(before[0]), int(before[1]), int(before[2])
                            cursor.execute(
                                f"UPDATE players SET {column}=? WHERE id=?",
                                (value, str(user_id)),
                            )
                            cursor.execute(
                                "SELECT elo, games_won, games_lost FROM players WHERE id=?",
                                (str(user_id),),
                            )
                            after = cursor.fetchone() or (old_elo, old_w, old_l)
                            new_elo, new_w, new_l = int(after[0]), int(after[1]), int(after[2])
                            conn.commit()
                    if missing_player:
                        result_embed = discord.Embed(
                            title="Operation Aborted",
                            description=f"{player_name} is no longer registered. No changes were applied.",
                            color=discord.Color.red(),
                        )
                    else:
                        lb_cache_invalidate(locked_cid)
                        lb_cache_rebuild(self.bot, locked_cid)
                        await sync_league_roles_for_group(
                            self.bot,
                            ctx.guild,
                            player_transitions={
                                int(user_id): (
                                    old_elo,
                                    old_w + old_l,
                                    new_elo,
                                    new_w + new_l,
                                    player_name,
                                )
                            },
                        )
                        result_embed = discord.Embed(
                            title=updated_title,
                            description=updated_desc,
                            color=discord.Color.green(),
                        )
            else:
                result_embed = discord.Embed(
                    title="Operation Canceled",
                    description=cancel_desc,
                    color=discord.Color.red(),
                )
        except asyncio.TimeoutError:
            result_embed = discord.Embed(
                title="Timeout",
                description=timeout_desc,
                color=discord.Color.red(),
            )

        await self._remove_bot_reactions(message)
        await message.edit(embed=result_embed)

    # ------------------------------------------------------------------
    # Single-stat setters
    # ------------------------------------------------------------------

    @commands.hybrid_command(
        name="set_e",
        aliases=["set_eid"],
        description="Set the Elo of a player by @mention or Discord ID (admin only).",
        help="Set the Elo of a player by @mention or Discord ID (admin only).",
        with_app_command=True,
    )
    @app_commands.describe(player="@mention or Discord user ID", elo="New Elo value")
    @app_commands.guild_only()
    @commands.check(is_admin)
    async def set_e(self, ctx: commands.Context, player: str, elo: int) -> None:
        resolved = await self._resolve_registered_player(ctx, player)
        if resolved is None:
            return
        user_id, player_name, _, _ = resolved
        await self._confirm_and_apply_single_stat(
            ctx,
            user_id=user_id,
            player_name=player_name,
            column="elo",
            value=elo,
            confirm_title="Confirm Elo Change",
            confirm_desc=f"Are you sure you want to set {player_name}'s Elo to {elo}?",
            updated_title="Elo Updated",
            updated_desc=f"{player_name}'s Elo has been set to {elo}.",
            cancel_desc="Set Elo operation has been canceled.",
            timeout_desc="Set Elo confirmation timed out. Please try again.",
        )

    @commands.hybrid_command(
        name="set_w",
        aliases=["set_wid"],
        description="Set the win count of a player by @mention or Discord ID (admin only).",
        help="Set the win count of a player by @mention or Discord ID (admin only).",
        with_app_command=True,
    )
    @app_commands.describe(player="@mention or Discord user ID", wins="New win count")
    @app_commands.guild_only()
    @commands.check(is_admin)
    async def set_w(self, ctx: commands.Context, player: str, wins: int) -> None:
        resolved = await self._resolve_registered_player(ctx, player)
        if resolved is None:
            return
        user_id, player_name, _, _ = resolved
        await self._confirm_and_apply_single_stat(
            ctx,
            user_id=user_id,
            player_name=player_name,
            column="games_won",
            value=wins,
            confirm_title="Confirm Action",
            confirm_desc=f"Are you sure you want to set {player_name}'s games won to {wins}?",
            updated_title="Win Count Updated",
            updated_desc=f"{player_name}'s games won has been set to {wins}.",
            cancel_desc=f"Win count update for {player_name} has been canceled.",
            timeout_desc="Set win count confirmation timed out. Please try again.",
        )

    @commands.hybrid_command(
        name="set_l",
        aliases=["set_lid"],
        description="Set the loss count of a player by @mention or Discord ID (admin only).",
        help="Set the loss count of a player by @mention or Discord ID (admin only).",
        with_app_command=True,
    )
    @app_commands.describe(player="@mention or Discord user ID", losses="New loss count")
    @app_commands.guild_only()
    @commands.check(is_admin)
    async def set_l(self, ctx: commands.Context, player: str, losses: int) -> None:
        resolved = await self._resolve_registered_player(ctx, player)
        if resolved is None:
            return
        user_id, player_name, _, _ = resolved
        await self._confirm_and_apply_single_stat(
            ctx,
            user_id=user_id,
            player_name=player_name,
            column="games_lost",
            value=losses,
            confirm_title="Confirm Action",
            confirm_desc=f"Are you sure you want to set {player_name}'s games lost to {losses}?",
            updated_title="Loss Count Updated",
            updated_desc=f"{player_name}'s games lost has been set to {losses}.",
            cancel_desc=f"Loss count update for {player_name} has been canceled.",
            timeout_desc="Set loss count confirmation timed out. Please try again.",
        )

    @commands.hybrid_command(
        name="set_g",
        aliases=["set_gid"],
        description="Set the monthly game count of a player by @mention or Discord ID (admin only).",
        help="Set the monthly game count of a player by @mention or Discord ID (admin only).",
        with_app_command=True,
    )
    @app_commands.describe(
        player="@mention or Discord user ID",
        games_played="New monthly games played count",
    )
    @app_commands.guild_only()
    @commands.check(is_admin)
    async def set_g(
        self, ctx: commands.Context, player: str, games_played: int
    ) -> None:
        resolved = await self._resolve_registered_player(ctx, player)
        if resolved is None:
            return
        user_id, player_name, games_won, games_lost = resolved
        total_games = games_won + games_lost
        if games_played > total_games:
            await ctx.send(
                embed=discord.Embed(
                    title="Invalid Game Count",
                    description=(
                        f"The specified game count {games_played} exceeds the total "
                        f"games played {total_games}."
                    ),
                    color=discord.Color.red(),
                )
            )
            return
        await self._confirm_and_apply_single_stat(
            ctx,
            user_id=user_id,
            player_name=player_name,
            column="games_played_this_month",
            value=games_played,
            confirm_title="Confirm Action",
            confirm_desc=(
                f"Are you sure you want to set {player_name}'s monthly game count to "
                f"{games_played}?"
            ),
            updated_title="Monthly Games Played Updated",
            updated_desc=f"{player_name}'s monthly game count has been set to {games_played}.",
            cancel_desc="Game count update has been canceled.",
            timeout_desc="Game count update confirmation timed out. Please try again.",
        )

    # ------------------------------------------------------------------
    # Full stats setter
    # ------------------------------------------------------------------

    @commands.hybrid_command(
        name="set_stats",
        description="Set all stats (Elo, wins, losses, monthly games) by @mention or Discord ID (admin only).",
        help=(
            "Set all stats (Elo, wins, losses, monthly games) for a player by "
            "@mention or Discord ID (admin only)."
        ),
        with_app_command=True,
    )
    @app_commands.describe(
        player="@mention or Discord user ID",
        elo="New Elo value",
        games_won="New win count",
        games_lost="New loss count",
        games_played="New monthly games played value",
    )
    @app_commands.guild_only()
    @commands.check(is_admin)
    async def set_stats(
        self,
        ctx: commands.Context,
        player: str,
        elo: int,
        games_won: int,
        games_lost: int,
        games_played: int,
    ) -> None:
        resolved = await self._resolve_registered_player(ctx, player)
        if resolved is None:
            return
        user_id, player_name, _, _ = resolved

        total_games = games_won + games_lost
        if games_played > total_games:
            await ctx.send(
                embed=discord.Embed(
                    title="Invalid Game Count",
                    description=(
                        f"The specified monthly game count {games_played} exceeds the "
                        f"total games played {total_games}."
                    ),
                    color=discord.Color.red(),
                )
            )
            return

        embed = discord.Embed(
            title="Confirm Stats Update",
            description=(
                f"Are you sure you want to update {player_name}'s stats?\n"
                f"🔥 **Elo**: {elo}\n"
                f"🏆 **Games Won**: {games_won}\n"
                f"💀 **Games Lost**: {games_lost}\n"
                f"🎮 **Monthly Games Played**: {games_played}\n\n"
                f"React with {YES_EMOJI} to confirm or {NO_EMOJI} to cancel within 5 minutes."
            ),
            color=discord.Color.orange(),
        )
        locked_cid = resolve_canonical_guild_id(ctx.guild.id)
        message = await ctx.send(embed=embed)
        await message.add_reaction(YES_EMOJI)
        await message.add_reaction(NO_EMOJI)

        def check(reaction, user):
            return (
                user == ctx.author
                and str(reaction.emoji) in [YES_EMOJI, NO_EMOJI]
                and reaction.message.id == message.id
            )

        try:
            reaction, _ = await self.bot.wait_for(
                "reaction_add", timeout=300.0, check=check
            )
            if str(reaction.emoji) == YES_EMOJI:
                state_now = get_server_state(ctx.guild.id)
                if ctx.guild.id != PRIVATE_GUILD_ID and state_now is not None and not bool(state_now["is_active"]):
                    result_embed = discord.Embed(
                        title="Operation Aborted",
                        description="EloBot was shut down on this server while waiting for confirmation. No changes were applied.",
                        color=discord.Color.orange(),
                    )
                elif resolve_canonical_guild_id(ctx.guild.id) != locked_cid:
                    result_embed = discord.Embed(
                        title="Operation Aborted",
                        description="This server's group membership changed while waiting for confirmation. No changes were applied.",
                        color=discord.Color.red(),
                    )
                else:
                    missing_player = False
                    with db_connection(locked_cid) as (conn, cursor):
                        cursor.execute(
                            "SELECT elo, games_won, games_lost FROM players WHERE id=?",
                            (str(user_id),),
                        )
                        before = cursor.fetchone()
                        if before is None:
                            missing_player = True
                        else:
                            old_elo, old_w, old_l = int(before[0]), int(before[1]), int(before[2])
                            cursor.execute(
                                "UPDATE players SET elo=?, games_won=?, games_lost=?, "
                                "games_played_this_month=? WHERE id=?",
                                (elo, games_won, games_lost, games_played, str(user_id)),
                            )
                            conn.commit()
                    if missing_player:
                        result_embed = discord.Embed(
                            title="Operation Aborted",
                            description=f"{player_name} is no longer registered. No changes were applied.",
                            color=discord.Color.red(),
                        )
                    else:
                        lb_cache_invalidate(locked_cid)
                        lb_cache_rebuild(self.bot, locked_cid)
                        await sync_league_roles_for_group(
                            self.bot,
                            ctx.guild,
                            player_transitions={
                                int(user_id): (
                                    old_elo,
                                    old_w + old_l,
                                    int(elo),
                                    int(games_won) + int(games_lost),
                                    player_name,
                                )
                            },
                        )
                        result_embed = discord.Embed(
                            title="Stats Updated",
                            description=(
                                f"{player_name}'s stats have been updated:\n"
                                f"🔥 **Elo**: {elo}\n"
                                f"🏆 **Games Won**: {games_won}\n"
                                f"💀 **Games Lost**: {games_lost}\n"
                                f"🎮 **Monthly Games Played**: {games_played}"
                            ),
                            color=discord.Color.green(),
                        )
            else:
                result_embed = discord.Embed(
                    title="Operation Canceled",
                    description="Stats update has been canceled.",
                    color=discord.Color.red(),
                )
        except asyncio.TimeoutError:
            result_embed = discord.Embed(
                title="Timeout",
                description="Stats update confirmation timed out. Please try again.",
                color=discord.Color.red(),
            )

        await self._remove_bot_reactions(message)
        await message.edit(embed=result_embed)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AdminEloSettersCog(bot))
