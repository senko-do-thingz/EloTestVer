"""
Guard helpers for private commands.

Private/management commands are strictly locked to PRIVATE_GUILD_ID
(1048217847198916618). External servers (standalone, primary, or linked
secondary) can never gain private access via -devmode.
"""

from __future__ import annotations

import discord
from discord.ext import commands

from utils.logger import PRIVATE_GUILD_ID


def is_private_allowed(guild: discord.Guild | None) -> bool:
    """Return True only when running inside PRIVATE_GUILD_ID."""
    if guild is None:
        return False
    return int(guild.id) == PRIVATE_GUILD_ID


async def send_not_available(ctx: commands.Context) -> None:
    """Send the standard 'not available in this server' embed."""
    await ctx.send(
        embed=discord.Embed(
            title="Not Available",
            description="This command is not available in this server.",
            color=discord.Color.red(),
        )
    )


def can_target_guild(ctx_guild: discord.Guild | None, target_guild_id: int) -> bool:
    """Return True if a command run in ``ctx_guild`` may target ``target_guild_id``.

    Regular servers may only target their own guild ID. Only PRIVATE_GUILD_ID
    may target another server's guild ID.
    """
    if ctx_guild is None:
        return False
    if target_guild_id == ctx_guild.id:
        return True
    return is_private_allowed(ctx_guild)


async def send_cross_server_denied(ctx: commands.Context) -> None:
    """Send the standard 'cannot target another server' embed."""
    await ctx.send(
        embed=discord.Embed(
            title="Permission Denied",
            description="You can only run this command for the current server.",
            color=discord.Color.red(),
        )
    )
