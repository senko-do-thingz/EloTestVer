from __future__ import annotations

import discord
from discord.ext import commands

from utils.logger import bot_log
from utils.private_guard import is_private_allowed, send_not_available

_MAX_DESC_LEN = 3800


def _format_guild_lines(guilds: list[discord.Guild]) -> list[str]:
    sorted_guilds = sorted(
        guilds,
        key=lambda g: (-(g.member_count or 0), (g.name or "").lower()),
    )
    lines: list[str] = []
    for idx, guild in enumerate(sorted_guilds, start=1):
        members = guild.member_count if guild.member_count is not None else "?"
        member_word = "member" if members == 1 else "members"
        lines.append(f"`{idx}.` **{guild.name}** (`{guild.id}`) - {members} {member_word}")
    return lines


def _chunk_lines(lines: list[str], max_len: int = _MAX_DESC_LEN) -> list[str]:
    if not lines:
        return ["EloBot is not in any servers."]
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0
    for line in lines:
        added_len = len(line) + (1 if current else 0)
        if current and current_len + added_len > max_len:
            chunks.append("\n".join(current))
            current = [line]
            current_len = len(line)
        else:
            current.append(line)
            current_len += added_len
    if current:
        chunks.append("\n".join(current))
    return chunks


class PrivateServersCog(commands.Cog, name="PrivateServers"):
    """Private diagnostics command listing all servers the bot is currently in."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.command(name="servers", hidden=True)
    async def servers(self, ctx: commands.Context):
        """List all servers the bot is currently in (private guild only)."""
        if not is_private_allowed(ctx.guild):
            await send_not_available(ctx)
            return

        guilds = list(self.bot.guilds)
        lines = _format_guild_lines(guilds)
        chunks = _chunk_lines(lines)
        total_pages = len(chunks)

        for page_idx, chunk in enumerate(chunks, start=1):
            title = f"Servers ({len(guilds)})"
            if total_pages > 1:
                title += f" - Page {page_idx}/{total_pages}"
            embed = discord.Embed(
                title=title,
                description=chunk,
                color=discord.Color.blue(),
            )
            await ctx.send(embed=embed)

        await bot_log(
            ctx.bot,
            ctx.guild.id,
            "Command used: -servers",
            level="INFO",
            fields={
                "User": f"{ctx.author.mention} ({ctx.author.id})",
                "Server Count": str(len(guilds)),
            },
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(PrivateServersCog(bot))
