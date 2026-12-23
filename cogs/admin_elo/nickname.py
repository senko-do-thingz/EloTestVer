"""-nickname: assign a short nickname to a server ID.

Used purely for file naming in -get_lb, -sum_lb, and the automatic monthly
-decay task (e.g. "QS_S6M3.db" instead of a raw server ID), so archives are
easier to tell apart at a glance.

Prefix-only, admin-only (Elo Bot Manager role). No longer restricted to the
private/management guild - any server's admin can set their own server's
nickname (previously lived under cogs/private/, see that folder's other
commands for the private-guild-only equivalents).
"""

from __future__ import annotations

import discord
from discord.ext import commands

from db.elo_db import get_nickname, set_nickname
from db.server_control_db import resolve_canonical_guild_id
from utils import is_primary_admin, is_special_check_error
from utils.logger import bot_log
from utils.private_guard import (
    can_target_guild,
    is_private_allowed,
    send_cross_server_denied,
)


def _parse_nickname_args(
    ctx: commands.Context, raw_args: str
) -> tuple[int, str]:
    """Parse ``-nickname <name>`` or ``-nickname <server_id> <name>``.

    Regular servers default to ``ctx.guild.id`` and only treat a leading
    numeric token as a ``server_id`` when it matches the current guild,
    matches a known bot guild, looks like a Discord snowflake (17+ digits),
    or when invoked from the private/management guild.
    """
    text = raw_args.strip()
    parts = text.split(None, 1)
    if len(parts) == 2 and parts[0].isdigit():
        candidate_id = int(parts[0])
        is_explicit_server_id = (
            len(parts[0]) >= 17
            or (ctx.guild is not None and candidate_id == ctx.guild.id)
            or (ctx.bot is not None and ctx.bot.get_guild(candidate_id) is not None)
            or is_private_allowed(ctx.guild)
        )
        if is_explicit_server_id:
            return candidate_id, parts[1].strip()
    return ctx.guild.id, text


class AdminEloNicknameCog(commands.Cog, name="AdminEloNickname"):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_command_error(self, ctx: commands.Context, error: Exception) -> None:
        if is_special_check_error(error):
            return
        if isinstance(error, commands.CheckFailure):
            await ctx.send(
                embed=discord.Embed(
                    title="Permission Denied",
                    description="You do not have permission to use this admin command.",
                    color=discord.Color.red(),
                )
            )
            return
        raise error

    @commands.command(
        name="nickname",
        help="Set this server's nickname, used for -get_lb/-sum_lb/-decay file names (admin only).",
    )
    @commands.check(is_primary_admin)
    async def nickname(
        self, ctx: commands.Context, *, args: str
    ) -> None:
        """
        Usage:
          -nickname <name>
          -nickname <server_id> <name>   (server_id for other servers: private guild only)
        """
        if ctx.guild is None:
            return

        guild_id, name = _parse_nickname_args(ctx, args)

        canonical_id = resolve_canonical_guild_id(ctx.guild.id)
        if not can_target_guild(ctx.guild, guild_id) and guild_id != canonical_id:
            await send_cross_server_denied(ctx)
            return

        if not name or len(name) > 32:
            await ctx.send(
                embed=discord.Embed(
                    title="Invalid Nickname",
                    description="Nickname must be 1-32 characters.",
                    color=discord.Color.red(),
                )
            )
            return

        target_id = resolve_canonical_guild_id(guild_id)
        old_name = get_nickname(target_id)
        set_nickname(target_id, name)

        desc = (
            f"Updated server `{target_id}`'s nickname from `{old_name}` to `{name}`."
            if old_name
            else f"Set server `{target_id}`'s nickname to `{name}`."
        )
        await ctx.send(
            embed=discord.Embed(
                title="Nickname Updated",
                description=desc,
                color=discord.Color.green(),
            )
        )

        await bot_log(
            ctx.bot,
            ctx.guild.id if ctx.guild else 0,
            "Command used: -nickname",
            level="INFO",
            fields={
                "User": f"{ctx.author.mention} ({ctx.author.id})",
                "Server": str(guild_id),
                "Nickname": name,
            },
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(AdminEloNicknameCog(bot))