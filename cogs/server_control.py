"""Per-server bot activation (/start, /shutdown) and setup readiness (-botstate)."""

from __future__ import annotations

import asyncio
import logging

import discord
from discord import app_commands
from discord.ext import commands

from config import PRIVATE_GUILD_ID
from db.elo_db import (
    db_exists,
    get_decay_log_channel_id,
    get_max_month,
    get_nickname,
    get_season_month,
)
from db.server_control_db import (
    ensure_server_state_row,
    get_group_for_guild,
    get_linked_guild_ids,
    get_local_decay_log_channel_id,
    get_pending_primary_strip_roles,
    get_server_league_roles,
    is_group_primary,
    is_linked_secondary,
    is_server_active,
    resolve_canonical_guild_id,
    set_server_active,
)
from utils.guards import (
    is_admin,
    is_local_admin,
    is_special_check_error,
)
from utils.league import (
    get_league_announce_channel_ids,
    get_league_announce_channels,
    get_leagues,
)
from utils.logger import bot_log

logger = logging.getLogger(__name__)

_REQUIRED_BOT_PERMS = (
    ("view_channel", "View Channels"),
    ("send_messages", "Send Messages"),
    ("embed_links", "Embed Links"),
    ("attach_files", "Attach Files"),
    ("add_reactions", "Add Reactions"),
    ("manage_roles", "Manage Roles"),
)


class ServerControlCog(commands.Cog):
    """Commands: start, shutdown, botstate + on_guild_join default shutdown."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def cog_command_error(self, ctx: commands.Context, error: Exception) -> None:
        if is_special_check_error(error):
            return
        if isinstance(error, commands.CheckFailure):
            embed = discord.Embed(
                title="Permission Denied",
                description="You do not have permission to use this admin command.",
                color=discord.Color.red(),
            )
            if getattr(ctx, "interaction", None) is not None:
                await ctx.send(embed=embed, ephemeral=True)
            else:
                await ctx.send(embed=embed)
            return
        raise error

    async def cog_app_command_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        if is_special_check_error(error):
            return
        if isinstance(error, app_commands.CheckFailure):
            embed = discord.Embed(
                title="Permission Denied",
                description="You do not have permission to use this admin command.",
                color=discord.Color.red(),
            )
            if interaction.response.is_done():
                await interaction.followup.send(embed=embed, ephemeral=True)
            else:
                await interaction.response.send_message(embed=embed, ephemeral=True)
            return
        raise error

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild) -> None:
        """Brand-new servers explicitly start in the shut-down state (is_active = 0)."""
        ensure_server_state_row(guild.id, default_active=False)

    async def _maybe_schedule_start_reconcile(self, guild: discord.Guild) -> bool:
        """Schedule silent league-role reconciliation when a guild re-activates via /start."""
        import utils.league as _league_mod

        if is_linked_secondary(guild.id):
            reconcile_fn = getattr(_league_mod, "reconcile_secondary_on_start", None)
        elif (db_exists(guild.id) and get_leagues(guild.id)) or get_pending_primary_strip_roles(guild.id):
            reconcile_fn = getattr(_league_mod, "reconcile_primary_on_start", None)
        else:
            return False

        if reconcile_fn is None:
            return False

        async def _runner():
            try:
                await reconcile_fn(self.bot, guild, require_active=True)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "Failed to reconcile league roles on /start for guild %s", guild.id
                )

        _league_mod.register_secondary_sync_task(guild.id, _runner())
        return True

    def _needs_active_reconcile(self, guild: discord.Guild) -> bool:
        """Return True if an already-active guild still has missing or stale
        league role mappings, or queued deferred Primary role strips to repair."""
        if is_linked_secondary(guild.id):
            canonical_id = resolve_canonical_guild_id(guild.id)
            leagues = get_leagues(canonical_id) if db_exists(canonical_id) else []
            mapped_rows = get_server_league_roles(guild.id)
            primary_names = {row[0].casefold() for row in leagues}
            if any(row["league_name"].casefold() not in primary_names for row in mapped_rows):
                return True
            if not leagues:
                return False
            role_ids = {r.id for r in getattr(guild, "roles", []) or []}
            mapped = {
                row["league_name"].casefold(): row["role_id"]
                for row in mapped_rows
            }
            for row in leagues:
                rid = mapped.get(row[0].casefold())
                if rid is None or rid not in role_ids:
                    return True
            return False
        return bool(get_pending_primary_strip_roles(guild.id))

    # ------------------------------------------------------------------
    # /start & -start
    # ------------------------------------------------------------------

    @commands.hybrid_command(
        name="start",
        description="Activate EloBot on this server (admin only).",
        help="Activate EloBot on this server (admin only).",
        with_app_command=True,
    )
    @app_commands.guild_only()
    @commands.check(is_local_admin)
    async def start(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        if guild is None:
            return

        was_active = is_server_active(guild.id)
        set_server_active(guild.id, True, updated_by=ctx.author.id)

        reconcile_scheduled = False
        if not was_active or self._needs_active_reconcile(guild):
            reconcile_scheduled = await self._maybe_schedule_start_reconcile(guild)

        extra = ""
        if reconcile_scheduled:
            if is_linked_secondary(guild.id):
                extra = "\nSynchronising linked group league roles in the background."
            else:
                extra = "\nSynchronising league roles in the background."
        elif was_active:
            extra = "\n*(The bot was already active on this server.)*"

        await ctx.send(
            embed=discord.Embed(
                title="Bot Activated",
                description=(
                    f"EloBot is now **Active** on **{discord.utils.escape_markdown(guild.name)}**."
                    f"{extra}"
                ),
                color=discord.Color.green(),
            )
        )
        await bot_log(
            self.bot,
            guild.id,
            "Server activated: /start",
            level="INFO",
            fields={
                "User": f"{ctx.author.mention} ({ctx.author.id})",
                "Server": f"{guild.name} ({guild.id})",
                "Previous State": "Active" if was_active else "Shut down",
            },
        )

    # ------------------------------------------------------------------
    # /shutdown & -shutdown
    # ------------------------------------------------------------------

    @commands.hybrid_command(
        name="shutdown",
        description="Shut down EloBot on this server (admin only).",
        help="Shut down EloBot on this server (admin only).",
        with_app_command=True,
    )
    @app_commands.guild_only()
    @commands.check(is_local_admin)
    async def shutdown(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        if guild is None:
            return

        if guild.id == PRIVATE_GUILD_ID:
            await ctx.send(
                embed=discord.Embed(
                    title="Cannot Shut Down Management Server",
                    description=(
                        "The management server is always active and cannot "
                        "be shut down."
                    ),
                    color=discord.Color.orange(),
                )
            )
            return

        was_active = is_server_active(guild.id)
        set_server_active(guild.id, False, updated_by=ctx.author.id)
        import utils.league as _league_mod

        await _league_mod.cancel_secondary_sync_task(guild.id)
        reporting_cog = self.bot.get_cog("ReportingCog") if hasattr(self.bot, "get_cog") else None
        if reporting_cog is not None and hasattr(
            reporting_cog, "cancel_pending_reports_for_guild"
        ):
            reporting_cog.cancel_pending_reports_for_guild(guild.id)

        extra = "\n*(The bot was already shut down on this server.)*" if not was_active else ""
        await ctx.send(
            embed=discord.Embed(
                title="Bot Shut Down",
                description=(
                    f"EloBot is now **Shut down** on **{discord.utils.escape_markdown(guild.name)}**.\n"
                    "Regular commands, counting, and announcements are paused until an admin runs "
                    "`/start` or `-start`."
                    f"{extra}"
                ),
                color=discord.Color.orange(),
            )
        )
        await bot_log(
            self.bot,
            guild.id,
            "Server shut down: /shutdown",
            level="WARNING",
            fields={
                "User": f"{ctx.author.mention} ({ctx.author.id})",
                "Server": f"{guild.name} ({guild.id})",
                "Previous State": "Active" if was_active else "Shut down",
            },
        )

    # ------------------------------------------------------------------
    # /botstate & -botstate
    # ------------------------------------------------------------------

    def _resolve_guild_name(self, guild_id: int) -> str:
        guild = self.bot.get_guild(guild_id) if self.bot else None
        if guild is not None:
            return guild.name
        return f"Server {guild_id}"

    def build_botstate_embed(self, guild: discord.Guild) -> discord.Embed:
        """Build the setup-readiness checklist embed without creating phantom DBs."""
        physical_id = guild.id
        canonical_id = resolve_canonical_guild_id(physical_id)
        linked = is_linked_secondary(physical_id)
        primary = is_group_primary(physical_id)
        group = get_group_for_guild(physical_id)
        active = is_server_active(physical_id)

        required_missing: list[str] = []
        optional_notes: list[str] = []

        # 1. Bot State
        if active:
            state_val = "Active"
        else:
            state_val = "Shut down"
            required_missing.append("Activate the bot with `/start` or `-start`.")

        # 2. Server Group
        primary_name = self._resolve_guild_name(canonical_id)
        if linked and group:
            group_val = (
                f"Linked -> **{discord.utils.escape_markdown(group['group_name'])}** "
                f"(Primary: {discord.utils.escape_markdown(primary_name)})"
            )
        elif primary and group:
            linked_count = len(get_linked_guild_ids(physical_id))
            group_val = (
                f"Primary (**{discord.utils.escape_markdown(group['group_name'])}**, "
                f"{linked_count} linked)"
            )
        else:
            group_val = "Standalone"

        has_db = db_exists(canonical_id)

        # 3. Season & Month
        if has_db:
            season, month = get_season_month(canonical_id)
            max_month = get_max_month(canonical_id)
            if max_month is not None:
                season_val = f"Season {season} / Month {month} / Total {max_month}"
            else:
                season_val = f"Season {season} / Month {month} (total months not set)"
                if not linked:
                    required_missing.append("Set season length with `/months <total_months>`.")
        else:
            season_val = "Not initialised yet"
            if not linked:
                required_missing.append("Set season length with `/months <total_months>`.")

        # 4. Leagues & Roles
        leagues = get_leagues(canonical_id) if has_db else []
        role_by_id = {r.id: r for r in guild.roles}
        me = getattr(guild, "me", None)
        bot_top_role = getattr(me, "top_role", None) if me is not None else None

        if not leagues:
            leagues_val = "None configured"
            if not linked:
                required_missing.append("Configure leagues with `-ladd <number>`.")
        elif linked:
            mapped_rows = get_server_league_roles(physical_id)
            mapped_by_name = {row["league_name"].casefold(): row for row in mapped_rows}
            valid_count = 0
            above_top: list[str] = []
            for row in leagues:
                lname = row[0]
                mapping = mapped_by_name.get(lname.casefold())
                if mapping and mapping["role_id"] in role_by_id:
                    valid_count += 1
                    r_obj = role_by_id[mapping["role_id"]]
                    if bot_top_role is not None and r_obj >= bot_top_role:
                        above_top.append(lname)
            leagues_val = f"{valid_count}/{len(leagues)} league role(s) mapped"
            if valid_count < len(leagues):
                required_missing.append(
                    "Some group league roles are missing on this server "
                    "(run `/start` or ask a primary server admin to run `-lapply`)."
                )
            if above_top:
                leagues_val += f" ({len(above_top)} above bot's top role)"
                required_missing.append(
                    "Move the bot's role above these league role(s): "
                    + ", ".join(f"`{n}`" for n in above_top[:5])
                )
        else:
            valid_count = 0
            above_top: list[str] = []
            for row in leagues:
                r_obj = role_by_id.get(row[5])
                if r_obj is not None:
                    valid_count += 1
                    if bot_top_role is not None and r_obj >= bot_top_role:
                        above_top.append(row[0])
            leagues_val = f"{valid_count}/{len(leagues)} configured with valid server roles"
            if valid_count < len(leagues):
                required_missing.append(
                    "Some configured leagues are missing Discord roles on this server."
                )
            if above_top:
                leagues_val += f" ({len(above_top)} above bot's top role)"
                required_missing.append(
                    "Move the bot's role above these league role(s): "
                    + ", ".join(f"`{n}`" for n in above_top[:5])
                )

        # 5. League Announce Channels (local physical server)
        local_announce_ids = get_league_announce_channel_ids(physical_id)
        valid_announce = [
            ch for ch in (guild.get_channel(cid) for cid in local_announce_ids)
            if ch is not None
        ]
        if valid_announce:
            announce_val = ", ".join(ch.mention for ch in valid_announce[:5])
            if len(valid_announce) > 5:
                announce_val += f" (+{len(valid_announce) - 5} more)"
        elif linked:
            primary_guild = (
                self.bot.get_guild(canonical_id)
                if self.bot is not None and hasattr(self.bot, "get_guild")
                else None
            )
            primary_fallback_ok = (
                is_server_active(canonical_id)
                and primary_guild is not None
                and len(get_league_announce_channels(primary_guild)) > 0
            )
            if primary_fallback_ok:
                announce_val = (
                    "Not set locally *(falls back to Primary's `-lannounce`)*"
                )
            else:
                announce_val = "Not set *(optional)*"
                optional_notes.append(
                    "Configure a local league announcement channel with `-lannounce <#channel>`."
                )
        else:
            announce_val = "Not set"
            required_missing.append(
                "Configure a league announcement channel with `-lannounce <#channel>`."
            )

        # 6. Monthly Decay Log Channel (-decay_setup, per physical server)
        decay_cid = get_local_decay_log_channel_id(physical_id)
        decay_ch = (
            guild.get_channel(decay_cid)
            or (self.bot.get_channel(decay_cid) if self.bot else None)
        ) if decay_cid else None
        if decay_ch is not None:
            decay_val = decay_ch.mention
        elif decay_cid is not None:
            decay_val = f"Unknown channel (`{decay_cid}`)"
            required_missing.append(
                "Reconfigure the decay log channel with `-decay_setup <#channel>`."
            )
        elif linked:
            primary_decay_cid = get_local_decay_log_channel_id(canonical_id)
            primary_decay_ch = (
                self.bot.get_channel(primary_decay_cid)
                if (primary_decay_cid and self.bot)
                else None
            )
            if is_server_active(canonical_id) and primary_decay_ch is not None:
                decay_val = "Not set locally *(Primary receives logs)*"
            else:
                decay_val = "Not set *(optional)*"
                optional_notes.append(
                    "Set a local decay log channel with `-decay_setup <#channel>`."
                )
        else:
            decay_val = "Not set"
            required_missing.append("Set a decay log channel with `-decay_setup <#channel>`.")

        # 7. Server Nickname (-nickname, optional)
        if linked:
            nick_val = f"Managed by Primary (**{discord.utils.escape_markdown(primary_name)}**)"
        else:
            nick = get_nickname(canonical_id) if has_db else None
            if nick:
                nick_val = f"`{nick}`"
            else:
                nick_val = "Not set *(optional)*"
                optional_notes.append("Assign a short server nickname with `-nickname <name>`.")

        # 8. Bot Permissions
        missing_perms: list[str] = []
        if me is None or getattr(me, "guild_permissions", None) is None:
            perms_val = "Unavailable at present"
        else:
            perms = me.guild_permissions
            for attr, label in _REQUIRED_BOT_PERMS:
                if not getattr(perms, attr, False):
                    missing_perms.append(label)
            if missing_perms:
                perms_val = "Missing: " + ", ".join(missing_perms)
                required_missing.append(
                    "Grant EloBot the following permissions: " + ", ".join(missing_perms) + "."
                )
            else:
                perms_val = "All required permissions granted"

        all_set = len(required_missing) == 0
        if all_set:
            verdict = "**All Set** - This server is fully configured and ready!"
            if optional_notes:
                verdict += "\n\n**Optional Recommendations:**\n" + "\n".join(
                    f"- {item}" for item in optional_notes
                )
        else:
            verdict = "**Action Needed (Required):**\n" + "\n".join(
                f"- {item}" for item in required_missing
            )
            if optional_notes:
                verdict += "\n\n**Optional Recommendations:**\n" + "\n".join(
                    f"- {item}" for item in optional_notes
                )

        embed = discord.Embed(
            title=f"Bot State - {guild.name}",
            color=discord.Color.green() if all_set else discord.Color.orange(),
        )
        embed.add_field(name="Bot State", value=state_val, inline=True)
        embed.add_field(name="Server Group", value=group_val, inline=True)
        embed.add_field(name="Season & Month", value=season_val, inline=False)
        embed.add_field(name="Leagues & Roles", value=leagues_val, inline=False)
        embed.add_field(name="League Announce Channel(s)", value=announce_val, inline=False)
        embed.add_field(name="Monthly Decay Log Channel", value=decay_val, inline=True)
        embed.add_field(name="Server Nickname", value=nick_val, inline=True)
        embed.add_field(name="Bot Permissions", value=perms_val, inline=False)
        embed.add_field(name="Verdict", value=verdict, inline=False)
        return embed

    @commands.hybrid_command(
        name="botstate",
        description="Show the setup readiness checklist for this server (admin only).",
        help="Show the setup readiness checklist for this server (admin only).",
        with_app_command=True,
    )
    @app_commands.guild_only()
    @commands.check(is_admin)
    async def botstate(self, ctx: commands.Context) -> None:
        if ctx.guild is None:
            return
        embed = self.build_botstate_embed(ctx.guild)
        await ctx.send(embed=embed)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ServerControlCog(bot))
