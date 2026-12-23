import discord
from discord.ext import commands

from db.elo_db import get_dev_mode, set_dev_mode
from utils import is_primary_admin, is_special_check_error
from utils.logger import bot_log


class UtilsCog(commands.Cog, name="Utils"):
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
        name="devmode",
        help=(
            "Toggle dev mode: shows Elo formula breakdown in -report/-rp "
            "and unlocks manual -decay on this server (admin only)."
        ),
    )
    @commands.check(is_primary_admin)
    async def devmode(self, ctx: commands.Context):
        new_state = not get_dev_mode(ctx.guild.id)
        set_dev_mode(ctx.guild.id, new_state)
        state_str = "enabled" if new_state else "disabled"
        await ctx.send(
            embed=discord.Embed(
                title="Dev Mode Updated",
                description=f"Dev mode is now **{state_str}** on this server.",
                color=discord.Color.green() if new_state else discord.Color.orange(),
            )
        )
        await bot_log(
            ctx.bot,
            ctx.guild.id if ctx.guild else 0,
            "Command used: -devmode",
            level="WARNING",
            fields={
                "User": f"{ctx.author.mention} ({ctx.author.id})",
                "Server": f"{ctx.guild.name} ({ctx.guild.id})" if ctx.guild else "DM",
                "New State": state_str,
            },
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(UtilsCog(bot))