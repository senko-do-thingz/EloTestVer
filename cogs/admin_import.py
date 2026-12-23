import os
import re
import discord
from discord.ext import commands

from db.elo_db import db_connection, get_nickname
from db.server_control_db import resolve_canonical_guild_id
from utils import (
    is_admin,
    is_primary_admin,
    is_special_check_error,
    aggregate_season_categories,
    build_leaderboard_categories,
    build_zip_bytes,
    sync_discord_ids_to_lb_archives,
    get_lb_root,
)
from utils.messages import plural
from utils.private_guard import can_target_guild, send_cross_server_denied


class AdminImportCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_command_error(self, ctx: commands.Context, error: Exception):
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
        help="Export all leaderboard stats to a zip file containing separate text files for each stat."
    )
    @commands.check(is_admin)
    async def get_lb(self, ctx: commands.Context):
        categories = build_leaderboard_categories(ctx.guild.id)
        if not categories:
            await ctx.send(
                embed=discord.Embed(
                    title="No Players Registered",
                    description="No players have registered on this server yet.",
                    color=discord.Color.orange(),
                )
            )
            return

        buf = build_zip_bytes(categories)
        canonical_id = resolve_canonical_guild_id(ctx.guild.id)
        nickname = get_nickname(canonical_id)
        zip_name = f"leaderboard_{nickname or canonical_id}.zip"
        await ctx.send(file=discord.File(buf, filename=zip_name))

    @commands.command(
        help="Sync all registered players' Discord IDs into archived lb/<server_id>/ files."
    )
    @commands.check(is_primary_admin)
    async def set_id(self, ctx: commands.Context, server_id: str | None = None):
        if server_id is None:
            if ctx.guild is None:
                return
            guild_id = ctx.guild.id
        else:
            try:
                guild_id = int(server_id)
            except ValueError:
                await ctx.send(
                    embed=discord.Embed(
                        title="Invalid Server ID",
                        description="Please provide a valid numeric server ID.",
                        color=discord.Color.red(),
                    )
                )
                return

        canonical_ctx_id = resolve_canonical_guild_id(ctx.guild.id) if ctx.guild else None
        if not can_target_guild(ctx.guild, guild_id) and guild_id != canonical_ctx_id:
            await send_cross_server_denied(ctx)
            return

        target_id = resolve_canonical_guild_id(guild_id)
        lb_root = get_lb_root(target_id)
        if not os.path.isdir(lb_root):
            await ctx.send(
                embed=discord.Embed(
                    title="Archive Not Found",
                    description="No leaderboard archive directory was found for this server.",
                    color=discord.Color.red(),
                )
            )
            return

        with db_connection(target_id) as (conn, cursor):
            cursor.execute("SELECT id, name FROM players")
            rows = cursor.fetchall()

        if not rows:
            await ctx.send(
                embed=discord.Embed(
                    title="No Players",
                    description="No registered players in the database.",
                    color=discord.Color.red(),
                )
            )
            return

        players_by_name = {name.lower(): str(discord_id) for discord_id, name in rows}
        files_updated, lines_updated, players_updated = sync_discord_ids_to_lb_archives(
            lb_root, players_by_name
        )

        if lines_updated == 0:
            description = (
                f"No matching entries found in `lb/` for the **{plural(len(rows), 'registered player')}**, "
                "or all IDs are already up to date."
            )
            color = discord.Color.orange()
        else:
            description = (
                f"Updated **{plural(lines_updated, 'line')}** across **{plural(files_updated, 'file')}** "
                f"for **{plural(players_updated, 'player')}** "
                f"(**{len(rows)}** registered in database)."
            )
            color = discord.Color.green()

        await ctx.send(
            embed=discord.Embed(
                title="Discord IDs Updated",
                description=description,
                color=color,
            )
        )

    @commands.command(
        help="Calculate and export the total leaderboard for a specific season from a given server's lb/ folder."
    )
    @commands.check(is_primary_admin)
    async def sum_lb(
        self, ctx: commands.Context, arg1: str, arg2: str | None = None
    ):
        if arg2 is None:
            if ctx.guild is None:
                return
            server_id = ctx.guild.id
            season = arg1
        else:
            try:
                server_id = int(arg1)
            except ValueError:
                await ctx.send(
                    embed=discord.Embed(
                        title="Invalid Server ID",
                        description="Please provide a valid numeric server ID.",
                        color=discord.Color.red(),
                    )
                )
                return
            season = arg2

        canonical_ctx_id = resolve_canonical_guild_id(ctx.guild.id) if ctx.guild else None
        if not can_target_guild(ctx.guild, server_id) and server_id != canonical_ctx_id:
            await send_cross_server_denied(ctx)
            return
        season_match = re.search(r"\d+", season)
        if not season_match:
            await ctx.send(
                embed=discord.Embed(
                    title="Invalid Season Format",
                    description=(
                        "Please provide a valid season number (for example, `S2`, `Season 2`, or `2`)."
                    ),
                    color=discord.Color.red(),
                )
            )
            return
        season_num = int(season_match.group())
        target_id = resolve_canonical_guild_id(server_id)
        base = get_lb_root(target_id)
        if not os.path.isdir(base):
            await ctx.send(
                embed=discord.Embed(
                    title="Archive Not Found",
                    description=f"No leaderboard archive was found for server `{target_id}`.",
                    color=discord.Color.red(),
                )
            )
            return

        # Find season directory (case-insensitive)
        seasons = [d for d in os.listdir(base) if os.path.isdir(os.path.join(base, d))]
        season_name = None
        for s in seasons:
            if re.match(r"^season\s+" + str(season_num) + r"$", s, re.IGNORECASE):
                season_name = s
                break

        if not season_name:
            await ctx.send(
                embed=discord.Embed(
                    title="Season Not Found",
                    description=f"No archive was found for Season {season_num} on server `{target_id}`.",
                    color=discord.Color.red(),
                )
            )
            return

        season_path = os.path.join(base, season_name)
        months = [
            d
            for d in os.listdir(season_path)
            if os.path.isdir(os.path.join(season_path, d)) and d.lower() != "overall"
        ]
        if not months:
            await ctx.send(
                embed=discord.Embed(
                    title="No Data Found",
                    description=f"No month data found in {season_name}.",
                    color=discord.Color.red(),
                )
            )
            return

        categories = aggregate_season_categories(season_path)
        if not categories:
            await ctx.send(
                embed=discord.Embed(
                    title="No Data Found",
                    description=f"No valid data found in {season_name}.",
                    color=discord.Color.red(),
                )
            )
            return

        buf = build_zip_bytes(categories)
        nickname = get_nickname(target_id)
        zip_name = f"sum_lb_{season_name.replace(' ', '_')}_{nickname or target_id}.zip"
        await ctx.send(file=discord.File(buf, filename=zip_name))


async def setup(bot: commands.Bot):
    await bot.add_cog(AdminImportCog(bot))