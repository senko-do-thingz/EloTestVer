"""Self-service Server Groups workflow and restart-safe 24h approval UI."""

from __future__ import annotations

import asyncio
import logging
import re
import time

import discord
from discord.ext import commands, tasks

from config import NO_EMOJI, PRIVATE_GUILD_ID, YES_EMOJI
from db.elo_db import db_connection, db_exists
from utils.messages import plural
from db.server_control_db import (
    approve_and_link_group_request,
    block_guild,
    cancel_pending_requests_for_guild,
    clear_local_announce_channels,
    clear_server_league_roles,
    create_group,
    create_group_request,
    deny_and_block_group_request,
    disband_group,
    expire_stale_requests,
    get_group_by_name,
    get_group_by_primary,
    get_group_for_guild,
    get_group_request,
    get_linked_guild_ids,
    get_pending_request_for_pair,
    get_server_state,
    is_group_primary,
    is_guild_blocked,
    is_linked_secondary,
    is_server_active,
    list_blocked_guilds,
    list_pending_requests_for_primary,
    set_group_request_message,
    set_server_active,
    transition_group_request,
    unblock_guild,
    unlink_guild_from_group,
    update_group_request_channel,
)
from utils.guards import (
    check_view_server_active,
    is_admin,
    is_local_admin,
    is_local_admin_interaction,
    is_special_check_error,
)
from utils.lb_cache import invalidate as lb_cache_invalidate
from utils.logger import bot_log

logger = logging.getLogger(__name__)

_GROUP_NAME_RE = re.compile(r"^[\x20-\x7E\u00A0-\u024F\u1E00-\u1EFF]{2,32}$")

_ACTION_STYLES = {
    "approve": ("Approve", discord.ButtonStyle.success),
    "deny": ("Deny", discord.ButtonStyle.secondary),
    "block": ("Deny & Block", discord.ButtonStyle.danger),
}


class GroupApprovalButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"group_req:(?P<action>approve|deny|block):(?P<request_id>\d+)",
):
    """Restart-safe persistent approval button backed solely by SQLite request ID."""

    def __init__(self, action: str, request_id: int, *, disabled: bool = False) -> None:
        label, style = _ACTION_STYLES[action]
        super().__init__(
            discord.ui.Button(
                label=label,
                style=style,
                custom_id=f"group_req:{action}:{request_id}",
                disabled=disabled,
            )
        )
        self.action = action
        self.request_id = int(request_id)

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
    ) -> "GroupApprovalButton":
        return cls(match.group("action"), int(match.group("request_id")))

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = interaction.client.get_cog("ServerGroupsCog")
        if cog is None:
            await interaction.response.send_message(
                "Server groups module is currently unavailable.",
                ephemeral=True,
            )
            return
        await cog.handle_approval_button(interaction, self.action, self.request_id)


def build_group_approval_view(
    request_id: int, *, disabled: bool = False
) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(GroupApprovalButton("approve", request_id, disabled=disabled))
    view.add_item(GroupApprovalButton("deny", request_id, disabled=disabled))
    view.add_item(GroupApprovalButton("block", request_id, disabled=disabled))
    return view


def _validate_group_name(name: str) -> str | None:
    cleaned = name.strip()
    if len(cleaned) < 2 or len(cleaned) > 32:
        return "Group name must be between 2 and 32 characters."
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        return "Group name cannot contain control characters."
    if not _GROUP_NAME_RE.match(cleaned):
        return "Group name contains unsupported characters."
    return None


class ServerGroupsCog(commands.Cog, name="ServerGroupsCog"):
    """Self-service Primary + Linked Server Group management commands."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._owned_sync_guilds: set[int] = set()

    async def cog_load(self) -> None:
        if self.bot is not None and hasattr(self.bot, "add_dynamic_items"):
            self.bot.add_dynamic_items(GroupApprovalButton)
        if not self.sweep_expired_requests.is_running():
            self.sweep_expired_requests.start()

    def cog_unload(self) -> None:
        if self.sweep_expired_requests.is_running():
            self.sweep_expired_requests.cancel()
        if self.bot is not None and hasattr(self.bot, "remove_dynamic_items"):
            try:
                self.bot.remove_dynamic_items(GroupApprovalButton)
            except Exception:
                pass
        from utils.league import _secondary_sync_tasks

        for gid in list(self._owned_sync_guilds):
            task = _secondary_sync_tasks.pop(gid, None)
            if task is not None and not task.done():
                task.cancel()
        self._owned_sync_guilds.clear()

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
        if isinstance(error, (commands.MissingRequiredArgument, commands.BadArgument, commands.ChannelNotFound)):
            await ctx.send(
                embed=discord.Embed(
                    title="Invalid Arguments",
                    description=str(error),
                    color=discord.Color.red(),
                )
            )
            return
        raise error

    # ------------------------------------------------------------------
    # Internal hooks to Task 06 league provisioning / cleanup
    # ------------------------------------------------------------------

    def _start_provision_task(
        self, primary_guild_id: int, secondary_guild: discord.Guild
    ) -> asyncio.Task:
        from utils.league import register_secondary_sync_task

        gid = secondary_guild.id
        self._owned_sync_guilds.add(gid)

        async def _tracked():
            try:
                await self._run_provision_secondary(primary_guild_id, secondary_guild)
            finally:
                self._owned_sync_guilds.discard(gid)

        return register_secondary_sync_task(gid, _tracked())

    async def _cancel_provision_task(self, secondary_guild_id: int) -> None:
        from utils.league import cancel_secondary_sync_task

        self._owned_sync_guilds.discard(int(secondary_guild_id))
        await cancel_secondary_sync_task(secondary_guild_id)

    def _cancel_pending_reports(self, guild_id: int) -> None:
        if self.bot is None or not hasattr(self.bot, "get_cog"):
            return
        reporting_cog = self.bot.get_cog("ReportingCog")
        cancel_fn = getattr(reporting_cog, "cancel_pending_reports_for_guild", None)
        if callable(cancel_fn):
            try:
                cancel_fn(guild_id)
            except Exception:
                logger.exception("Failed to cancel pending reports for guild %s", guild_id)

    def _is_still_local_admin(self, ctx: commands.Context) -> bool:
        guild = ctx.guild
        if guild is None:
            return False
        author = ctx.author
        get_member = getattr(guild, "get_member", None)
        if callable(get_member):
            fresh = get_member(author.id)
            if fresh is not None:
                author = fresh
        fresh_ctx = type("_CtxCheck", (), {"guild": guild, "author": author, "bot": self.bot})()
        return is_local_admin(fresh_ctx)

    async def _safe_edit_or_send(
        self,
        ctx: commands.Context,
        message: discord.Message,
        *,
        embed: discord.Embed,
    ) -> None:
        try:
            await message.edit(embed=embed)
        except Exception:
            try:
                await ctx.send(embed=embed)
            except Exception:
                pass

    @staticmethod
    def _truncate_lines(lines: list[str], max_len: int) -> str:
        out: list[str] = []
        total = 0
        for idx, line in enumerate(lines):
            remaining = len(lines) - idx - 1
            reserve = len(f"\n*...and {remaining} more.*") if remaining > 0 else 0
            add_len = len(line) + (1 if out else 0)
            if total + add_len + reserve > max_len:
                left = len(lines) - idx
                out.append(f"*...and {left} more.*")
                break
            out.append(line)
            total += add_len
        return "\n".join(out)

    async def _run_provision_secondary(
        self, primary_guild_id: int, secondary_guild: discord.Guild
    ) -> None:
        import utils.league as _league_mod

        fn = getattr(_league_mod, "provision_secondary_league_roles", None)
        if fn is None:
            return
        try:
            await fn(self.bot, primary_guild_id, secondary_guild)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "Background role provisioning failed for secondary guild %s",
                secondary_guild.id,
            )

    async def _run_cleanup_secondary(
        self, secondary_guild_id: int, *, db_guild_id: int | None = None
    ) -> bool:
        await self._cancel_provision_task(secondary_guild_id)
        import utils.league as _league_mod

        fn = getattr(_league_mod, "cleanup_secondary_league_roles", None)
        guild = self.bot.get_guild(secondary_guild_id) if self.bot else None
        if fn is not None and guild is not None:
            try:
                await fn(self.bot, guild, db_guild_id=db_guild_id)
                from db.server_control_db import get_server_league_roles

                return len(get_server_league_roles(secondary_guild_id)) == 0
            except Exception:
                logger.exception(
                    "Role cleanup failed for secondary guild %s", secondary_guild_id
                )
                return False
        clear_server_league_roles(secondary_guild_id)
        return True

    async def _disable_request_message(
        self,
        req: dict,
        *,
        status_title: str,
        status_note: str,
        color: discord.Color,
        fallback_message: discord.Message | None = None,
    ) -> None:
        embed = discord.Embed(
            title=status_title,
            description=status_note,
            color=color,
        )
        view = build_group_approval_view(req["id"], disabled=True)

        msg = None
        channel_id = req.get("channel_id")
        message_id = req.get("message_id")
        if channel_id and message_id and self.bot is not None:
            channel = self.bot.get_channel(channel_id)
            if channel is None:
                try:
                    channel = await self.bot.fetch_channel(channel_id)
                except Exception:
                    channel = None
            if channel is not None and hasattr(channel, "fetch_message"):
                try:
                    msg = await channel.fetch_message(message_id)
                except Exception:
                    msg = None

        if msg is None:
            msg = fallback_message
        if msg is None:
            return

        try:
            await msg.edit(embed=embed, view=view)
        except Exception:
            pass

    async def _notify_requester_dm(self, user_id: int, embed: discord.Embed) -> None:
        if self.bot is None:
            return
        try:
            user = self.bot.get_user(user_id) or await self.bot.fetch_user(user_id)
            if user is not None:
                await user.send(embed=embed)
        except Exception:
            pass

    def _guild_label(self, guild_id: int) -> str:
        guild = self.bot.get_guild(guild_id) if self.bot else None
        if guild is not None:
            return f"**{discord.utils.escape_markdown(guild.name)}** (`{guild_id}`)"
        return f"Server `{guild_id}`"

    async def _remove_bot_reactions(self, message: discord.Message) -> None:
        bot_user = getattr(self.bot, "user", None)
        if not bot_user:
            return
        for emoji in (YES_EMOJI, NO_EMOJI):
            try:
                await message.remove_reaction(emoji, bot_user)
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Shared atomic decision processor (buttons + text commands)
    # ------------------------------------------------------------------

    async def process_request_decision(
        self,
        action: str,
        request_id: int,
        *,
        actor_guild_id: int,
        actor_user_id: int,
        interaction: discord.Interaction | None = None,
        now: int | None = None,
    ) -> tuple[bool, str]:
        """Atomically approve, deny, or block a join request."""
        req = get_group_request(request_id)
        if req is None or req["primary_guild_id"] != int(actor_guild_id):
            msg = f"No pending join request found with ID `{request_id}` for this server."
            if interaction is not None:
                await interaction.response.send_message(msg, ephemeral=True)
            return False, msg

        ts = int(time.time()) if now is None else int(now)
        fallback_msg = getattr(interaction, "message", None) if interaction is not None else None

        # Handle already-expired request before atomic transition
        if req["status"] == "pending" and req["expires_at"] <= ts:
            expired = transition_group_request(
                request_id,
                "expired",
                require_unexpired=False,
                now=ts,
                handled_by=None,
            )
            msg = f"Join request `#{request_id}` has expired."
            if interaction is not None:
                await interaction.response.send_message(msg, ephemeral=True)
            if expired or fallback_msg is not None:
                await self._disable_request_message(
                    expired or req,
                    status_title=f"Join Request #{request_id} Expired",
                    status_note=(
                        f"Request from {self._guild_label(req['requester_guild_id'])} "
                        "expired after 24 hours."
                    ),
                    color=discord.Color.light_grey(),
                    fallback_message=fallback_msg,
                )
            return False, msg

        if req["status"] != "pending":
            msg = f"Join request `#{request_id}` was already handled (`{req['status']}`)."
            if interaction is not None:
                await interaction.response.send_message(msg, ephemeral=True)
                if fallback_msg is not None:
                    await self._disable_request_message(
                        req,
                        status_title=f"Join Request #{request_id} ({req['status'].title()})",
                        status_note=msg,
                        color=discord.Color.light_grey(),
                        fallback_message=fallback_msg,
                    )
            return False, msg

        requester_guild_id = req["requester_guild_id"]
        primary_guild_id = req["primary_guild_id"]
        group = get_group_by_primary(primary_guild_id)
        group_name = group["group_name"] if group else f"Group {primary_guild_id}"

        if action == "approve":
            target_guild = self.bot.get_guild(requester_guild_id) if self.bot else None
            if target_guild is None:
                canceled = transition_group_request(
                    request_id,
                    "canceled",
                    require_unexpired=False,
                    now=ts,
                    handled_by=actor_user_id,
                )
                msg = (
                    f"Cannot approve request `#{request_id}`: EloBot is no longer in "
                    f"server `{requester_guild_id}`. The request has been canceled."
                )
                if interaction is not None:
                    await interaction.response.send_message(
                        embed=discord.Embed(
                            title="Join Request Canceled",
                            description=msg,
                            color=discord.Color.red(),
                        ),
                        ephemeral=True,
                    )
                if canceled or fallback_msg is not None:
                    await self._disable_request_message(
                        canceled or req,
                        status_title=f"Join Request #{request_id} Canceled",
                        status_note=(
                            f"Request from `{requester_guild_id}` canceled: "
                            "EloBot is no longer in that server."
                        ),
                        color=discord.Color.light_grey(),
                        fallback_message=fallback_msg,
                    )
                return False, msg

            me = getattr(target_guild, "me", None)
            if me is None or not getattr(me.guild_permissions, "manage_roles", False):
                msg = (
                    f"Cannot approve request `#{request_id}`: EloBot does not have "
                    f"the `Manage Roles` permission on {self._guild_label(requester_guild_id)}."
                )
                if interaction is not None:
                    await interaction.response.send_message(
                        embed=discord.Embed(
                            title="Missing Bot Permission",
                            description=msg,
                            color=discord.Color.red(),
                        ),
                        ephemeral=True,
                    )
                return False, msg

            if is_group_primary(requester_guild_id) or is_linked_secondary(requester_guild_id):
                msg = (
                    f"Cannot approve request `#{request_id}`: "
                    f"{self._guild_label(requester_guild_id)} is already part of a group."
                )
                if interaction is not None:
                    await interaction.response.send_message(msg, ephemeral=True)
                return False, msg

            import utils.league as _league_mod

            _league_mod.ensure_local_announce_migrated(requester_guild_id)

            won, err_reason = approve_and_link_group_request(
                request_id,
                now=ts,
                handled_by=actor_user_id,
            )
            if won is None:
                msg = f"Cannot approve request `#{request_id}`: {err_reason}"
                if interaction is not None:
                    await interaction.response.send_message(msg, ephemeral=True)
                return False, msg

            lb_cache_invalidate(requester_guild_id)
            lb_cache_invalidate(primary_guild_id)

            target_active = is_server_active(requester_guild_id)
            if target_active:
                role_note = "Provisioning league roles in the background..."
                dm_role_note = "League roles are being provisioned in the background."
            else:
                role_note = (
                    "That server is currently shut down; league roles will be "
                    "provisioned automatically when an admin runs `/start` there."
                )
                dm_role_note = (
                    "Run `/start` on your server to activate EloBot and automatically "
                    "provision league roles."
                )

            # Acknowledge interaction immediately (< 3s Discord deadline) before background backfill
            ack_msg = (
                f"Approved request `#{request_id}`! {self._guild_label(requester_guild_id)} "
                f"is now linked to **{discord.utils.escape_markdown(group_name)}**. "
                f"{role_note}"
            )
            if interaction is not None:
                await interaction.response.send_message(ack_msg, ephemeral=True)

            await self._disable_request_message(
                won,
                status_title=f"Join Request #{request_id} Approved",
                status_note=(
                    f"{self._guild_label(requester_guild_id)} was **approved** by "
                    f"<@{actor_user_id}> and linked to **{discord.utils.escape_markdown(group_name)}**."
                ),
                color=discord.Color.green(),
                fallback_message=fallback_msg,
            )
            for other_req in won.get("canceled_other_requests") or []:
                await self._disable_request_message(
                    other_req,
                    status_title=f"Join Request #{other_req['id']} Canceled",
                    status_note=(
                        f"{self._guild_label(requester_guild_id)} joined another server group."
                    ),
                    color=discord.Color.light_grey(),
                )
            if target_active:
                self._start_provision_task(primary_guild_id, target_guild)
            await self._notify_requester_dm(
                req["requester_user_id"],
                discord.Embed(
                    title="Server Group Request Approved",
                    description=(
                        f"Your request (`#{request_id}`) to link {self._guild_label(requester_guild_id)} "
                        f"to group **{discord.utils.escape_markdown(group_name)}** has been **approved**!\n"
                        f"{dm_role_note}"
                    ),
                    color=discord.Color.green(),
                ),
            )
            return True, ack_msg

        # Deny or Deny & Block (atomic for Deny & Block)
        if action == "block":
            won, err_reason = deny_and_block_group_request(
                request_id,
                now=ts,
                handled_by=actor_user_id,
            )
            if won is None:
                msg = f"Cannot deny & block request `#{request_id}`: {err_reason}"
                if interaction is not None:
                    await interaction.response.send_message(msg, ephemeral=True)
                return False, msg
            verb = "denied and blocked"
            title = f"Join Request #{request_id} Denied & Blocked"
        else:
            won = transition_group_request(
                request_id,
                "denied",
                require_unexpired=True,
                now=ts,
                handled_by=actor_user_id,
            )
            if won is None:
                msg = f"Join request `#{request_id}` is no longer pending."
                if interaction is not None:
                    await interaction.response.send_message(msg, ephemeral=True)
                return False, msg
            verb = "denied"
            title = f"Join Request #{request_id} Denied"

        summary = (
            f"Request `#{request_id}` from {self._guild_label(requester_guild_id)} "
            f"has been **{verb}**."
        )
        if interaction is not None:
            await interaction.response.send_message(summary, ephemeral=True)

        await self._disable_request_message(
            won,
            status_title=title,
            status_note=(
                f"{self._guild_label(requester_guild_id)} was **{verb}** by <@{actor_user_id}>."
            ),
            color=discord.Color.red(),
            fallback_message=fallback_msg,
        )
        await self._notify_requester_dm(
            req["requester_user_id"],
            discord.Embed(
                title="Server Group Request Denied",
                description=(
                    f"Your request (`#{request_id}`) to link {self._guild_label(requester_guild_id)} "
                    f"to group **{discord.utils.escape_markdown(group_name)}** was **{verb}**."
                ),
                color=discord.Color.red(),
            ),
        )
        return True, summary

    async def handle_approval_button(
        self, interaction: discord.Interaction, action: str, request_id: int
    ) -> None:
        if not await check_view_server_active(interaction):
            return
        if not is_local_admin_interaction(interaction) or interaction.guild is None:
            await interaction.response.send_message(
                "You need the `Elo Bot Manager` role on this server to handle join requests.",
                ephemeral=True,
            )
            return
        ok, _msg = await self.process_request_decision(
            action,
            request_id,
            actor_guild_id=interaction.guild.id,
            actor_user_id=interaction.user.id,
            interaction=interaction,
        )
        if ok:
            await bot_log(
                self.bot,
                interaction.guild.id,
                f"Group join request button: {action}",
                level="WARNING",
                fields={
                    "User": f"{interaction.user.mention} ({interaction.user.id})",
                    "Request ID": str(request_id),
                    "Action": action,
                },
            )

    # ------------------------------------------------------------------
    # Background hourly expiry sweeper
    # ------------------------------------------------------------------

    @tasks.loop(hours=1)
    async def sweep_expired_requests(self) -> None:
        try:
            await self.run_expiry_sweep(delay=0.15)
        except Exception:
            logger.exception("Hourly group join-request expiry sweep failed")

    @sweep_expired_requests.before_loop
    async def before_sweep_expired_requests(self) -> None:
        if self.bot is not None:
            await self.bot.wait_until_ready()

    async def run_expiry_sweep(
        self, *, now: int | None = None, delay: float = 0.0
    ) -> int:
        expired_rows = expire_stale_requests(now=now)
        for idx, req in enumerate(expired_rows):
            await self._disable_request_message(
                req,
                status_title=f"Join Request #{req['id']} Expired",
                status_note=(
                    f"Request from {self._guild_label(req['requester_guild_id'])} "
                    "expired after 24 hours."
                ),
                color=discord.Color.light_grey(),
            )
            if delay > 0 and idx + 1 < len(expired_rows):
                await asyncio.sleep(delay)
        return len(expired_rows)

    # ------------------------------------------------------------------
    # on_guild_remove cleanup
    # ------------------------------------------------------------------

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        gid = guild.id
        await self._cancel_provision_task(gid)
        self._cancel_pending_reports(gid)
        if gid != PRIVATE_GUILD_ID:
            set_server_active(gid, False)

        if is_linked_secondary(gid):
            prev_primary = unlink_guild_from_group(gid)
            clear_server_league_roles(gid)
            clear_local_announce_channels(gid)
            lb_cache_invalidate(gid)
            if prev_primary is not None:
                lb_cache_invalidate(prev_primary)
        elif is_group_primary(gid):
            linked_ids, canceled_reqs = disband_group(gid)
            lb_cache_invalidate(gid)
            for req in canceled_reqs:
                await self._disable_request_message(
                    req,
                    status_title=f"Join Request #{req['id']} Canceled",
                    status_note="The target group was disbanded.",
                    color=discord.Color.light_grey(),
                )
            for lid in linked_ids:
                self._cancel_pending_reports(lid)
                lb_cache_invalidate(lid)
                await self._run_cleanup_secondary(lid, db_guild_id=gid)

        canceled_outgoing = cancel_pending_requests_for_guild(gid)
        for req in canceled_outgoing:
            await self._disable_request_message(
                req,
                status_title=f"Join Request #{req['id']} Canceled",
                status_note=f"Requesting server `{gid}` removed EloBot.",
                color=discord.Color.light_grey(),
            )

    # ------------------------------------------------------------------
    # Primary setup & lifecycle commands
    # ------------------------------------------------------------------

    @commands.command(
        name="group_create",
        help="Create a server group with this server as Primary. Usage: -group_create <group_name> <#request_channel>",
    )
    @commands.check(is_local_admin)
    async def group_create(
        self,
        ctx: commands.Context,
        group_name: str,
        request_channel: discord.TextChannel,
    ) -> None:
        if ctx.guild is None:
            return
        err = _validate_group_name(group_name)
        if err:
            await ctx.send(
                embed=discord.Embed(title="Invalid Group Name", description=err, color=discord.Color.red())
            )
            return

        if request_channel.guild.id != ctx.guild.id:
            await ctx.send(
                embed=discord.Embed(
                    title="Invalid Channel",
                    description="The request channel must belong to this server.",
                    color=discord.Color.red(),
                )
            )
            return

        me = ctx.guild.me
        if me is not None:
            perms = request_channel.permissions_for(me)
            view_ok = getattr(perms, "view_channel", True)
            history_ok = getattr(perms, "read_message_history", True)
            if not perms.send_messages or not perms.embed_links or not view_ok or not history_ok:
                await ctx.send(
                    embed=discord.Embed(
                        title="Missing Channel Permissions",
                        description=(
                            f"EloBot needs `View Channel`, `Send Messages`, `Embed Links`, and "
                            f"`Read Message History` in {request_channel.mention}."
                        ),
                        color=discord.Color.red(),
                    )
                )
                return

        try:
            grp = create_group(ctx.guild.id, group_name, request_channel.id)
        except ValueError as exc:
            await ctx.send(
                embed=discord.Embed(
                    title="Cannot Create Group",
                    description=str(exc),
                    color=discord.Color.red(),
                )
            )
            return

        for out_req in grp.get("canceled_outgoing_requests") or []:
            await self._disable_request_message(
                out_req,
                status_title=f"Join Request #{out_req['id']} Canceled",
                status_note=(
                    f"{self._guild_label(ctx.guild.id)} created its own server group."
                ),
                color=discord.Color.light_grey(),
            )

        await ctx.send(
            embed=discord.Embed(
                title="Server Group Created",
                description=(
                    f"Group **{discord.utils.escape_markdown(grp['group_name'])}** created with "
                    f"**{discord.utils.escape_markdown(ctx.guild.name)}** as Primary.\n"
                    f"Join requests will be posted to {request_channel.mention}.\n\n"
                    f"Other servers can request to join using `-group_join {grp['group_name']}`."
                ),
                color=discord.Color.green(),
            )
        )

    @commands.command(
        name="group_channel",
        help="Update the join-request channel for your server group (Primary admin only).",
    )
    @commands.check(is_local_admin)
    async def group_channel(
        self, ctx: commands.Context, request_channel: discord.TextChannel
    ) -> None:
        if ctx.guild is None:
            return
        if not is_group_primary(ctx.guild.id):
            await ctx.send(
                embed=discord.Embed(
                    title="Not a Group Primary",
                    description="Only a group's Primary server can update the request channel.",
                    color=discord.Color.red(),
                )
            )
            return
        if request_channel.guild.id != ctx.guild.id:
            await ctx.send(
                embed=discord.Embed(
                    title="Invalid Channel",
                    description="The request channel must belong to this server.",
                    color=discord.Color.red(),
                )
            )
            return

        me = ctx.guild.me
        if me is not None:
            perms = request_channel.permissions_for(me)
            view_ok = getattr(perms, "view_channel", True)
            history_ok = getattr(perms, "read_message_history", True)
            if not perms.send_messages or not perms.embed_links or not view_ok or not history_ok:
                await ctx.send(
                    embed=discord.Embed(
                        title="Missing Channel Permissions",
                        description=(
                            f"EloBot needs `View Channel`, `Send Messages`, `Embed Links`, and "
                            f"`Read Message History` in {request_channel.mention}."
                        ),
                        color=discord.Color.red(),
                    )
                )
                return

        update_group_request_channel(ctx.guild.id, request_channel.id)
        await ctx.send(
            embed=discord.Embed(
                title="Request Channel Updated",
                description=f"Group join requests will now be sent to {request_channel.mention}.",
                color=discord.Color.green(),
            )
        )

    @commands.command(
        name="group_disband",
        help="Disband this server's group and unlink all secondary servers (Primary admin only).",
    )
    @commands.check(is_local_admin)
    async def group_disband(self, ctx: commands.Context) -> None:
        if ctx.guild is None:
            return
        grp = get_group_by_primary(ctx.guild.id)
        if grp is None:
            await ctx.send(
                embed=discord.Embed(
                    title="Not a Group Primary",
                    description="This server does not own a server group.",
                    color=discord.Color.red(),
                )
            )
            return

        linked_ids = get_linked_guild_ids(ctx.guild.id)
        confirm_embed = discord.Embed(
            title="Confirm Group Disband",
            description=(
                f"Are you sure you wish to disband group "
                f"**{discord.utils.escape_markdown(grp['group_name'])}**?\n"
                f"- **{plural(len(linked_ids), 'linked server')}** will be unlinked and have their "
                "bot-created league roles cleaned up.\n"
                "- All pending join requests and blocklist entries will be cleared.\n\n"
                f"Please react with {YES_EMOJI} to confirm or {NO_EMOJI} to cancel within 5 minutes."
            ),
            color=discord.Color.orange(),
        )
        message = await ctx.send(embed=confirm_embed)
        try:
            await message.add_reaction(YES_EMOJI)
            await message.add_reaction(NO_EMOJI)
        except discord.HTTPException:
            await self._safe_edit_or_send(
                ctx,
                message,
                embed=discord.Embed(
                    title="Missing Permissions",
                    description="EloBot needs the `Add Reactions` permission in this channel to confirm group disband.",
                    color=discord.Color.red(),
                ),
            )
            return

        def check(reaction, user):
            return (
                user == ctx.author
                and str(reaction.emoji) in (YES_EMOJI, NO_EMOJI)
                and reaction.message.id == message.id
            )

        try:
            reaction, _ = await self.bot.wait_for("reaction_add", timeout=300.0, check=check)
        except asyncio.TimeoutError:
            await self._remove_bot_reactions(message)
            await self._safe_edit_or_send(
                ctx,
                message,
                embed=discord.Embed(
                    title="Disband Timed Out",
                    description="Group disband confirmation timed out.",
                    color=discord.Color.red(),
                ),
            )
            return

        await self._remove_bot_reactions(message)
        if str(reaction.emoji) != YES_EMOJI:
            await self._safe_edit_or_send(
                ctx,
                message,
                embed=discord.Embed(
                    title="Disband Canceled",
                    description="The group disband has been canceled.",
                    color=discord.Color.red(),
                ),
            )
            return

        state_now = get_server_state(ctx.guild.id)
        if ctx.guild.id != PRIVATE_GUILD_ID and state_now is not None and not bool(state_now["is_active"]):
            await self._safe_edit_or_send(
                ctx,
                message,
                embed=discord.Embed(
                    title="Disband Aborted",
                    description="EloBot was shut down on this server while waiting for confirmation.",
                    color=discord.Color.orange(),
                ),
            )
            return

        if not self._is_still_local_admin(ctx):
            await self._safe_edit_or_send(
                ctx,
                message,
                embed=discord.Embed(
                    title="Permission Denied",
                    description="You no longer have the `Elo Bot Manager` role on this server.",
                    color=discord.Color.red(),
                ),
            )
            return

        if get_group_by_primary(ctx.guild.id) is None:
            await self._safe_edit_or_send(
                ctx,
                message,
                embed=discord.Embed(
                    title="Group Already Disbanded",
                    description="This server group was already disbanded while waiting for confirmation.",
                    color=discord.Color.orange(),
                ),
            )
            return

        unlinked_ids, canceled_reqs = disband_group(
            ctx.guild.id, handled_by=ctx.author.id
        )
        self._cancel_pending_reports(ctx.guild.id)
        lb_cache_invalidate(ctx.guild.id)
        for req in canceled_reqs:
            await self._disable_request_message(
                req,
                status_title=f"Join Request #{req['id']} Canceled",
                status_note="The group was disbanded by a primary server admin.",
                color=discord.Color.light_grey(),
            )
        partial_cleanup = 0
        for lid in unlinked_ids:
            self._cancel_pending_reports(lid)
            lb_cache_invalidate(lid)
            if not await self._run_cleanup_secondary(lid, db_guild_id=ctx.guild.id):
                partial_cleanup += 1

        cleanup_note = (
            f"\nWarning: Role cleanup was incomplete on **{plural(partial_cleanup, 'server')}** "
            "(check bot `Manage Roles` permission / role hierarchy there)."
            if partial_cleanup
            else ""
        )
        await self._safe_edit_or_send(
            ctx,
            message,
            embed=discord.Embed(
                title="Server Group Disbanded",
                description=(
                    f"Group **{discord.utils.escape_markdown(grp['group_name'])}** has been disbanded.\n"
                    f"Unlinked **{plural(len(unlinked_ids), 'server')}** and canceled **{plural(len(canceled_reqs), 'pending request')}**."
                    f"{cleanup_note}"
                ),
                color=discord.Color.green(),
            ),
        )

    # ------------------------------------------------------------------
    # Secondary join request
    # ------------------------------------------------------------------

    @commands.command(
        name="group_join",
        help="Request to link this server to a group. Usage: -group_join <group_name>",
    )
    @commands.check(is_local_admin)
    async def group_join(self, ctx: commands.Context, *, group_name: str) -> None:
        if ctx.guild is None:
            return
        guild = ctx.guild

        # Pre-check 0: Mother/management server can never link as a subordinate secondary
        if guild.id == PRIVATE_GUILD_ID:
            await ctx.send(
                embed=discord.Embed(
                    title="Not Allowed on Management Server",
                    description=(
                        "The management server cannot join another server's "
                        "group as a linked secondary."
                    ),
                    color=discord.Color.red(),
                )
            )
            return

        # Pre-check 1: Manage Roles required on requesting server
        me = guild.me
        if me is None or not getattr(me.guild_permissions, "manage_roles", False):
            await ctx.send(
                embed=discord.Embed(
                    title="Missing Manage Roles Permission",
                    description=(
                        "EloBot requires the **`Manage Roles`** permission on this server "
                        "before joining a server group so it can synchronise league roles."
                    ),
                    color=discord.Color.red(),
                )
            )
            return

        # Pre-check 2: Must be standalone (not linked, and not a Primary even with 0 members)
        if is_linked_secondary(guild.id):
            await ctx.send(
                embed=discord.Embed(
                    title="Already Linked",
                    description="This server is already linked to a group. Use `-group_leave` first.",
                    color=discord.Color.red(),
                )
            )
            return
        if is_group_primary(guild.id):
            await ctx.send(
                embed=discord.Embed(
                    title="Already a Group Primary",
                    description=(
                        "This server already owns a group. You must run `-group_disband` "
                        "before joining another group."
                    ),
                    color=discord.Color.red(),
                )
            )
            return

        # Pre-check 3: Target group lookup, blocklist, pending check
        grp = get_group_by_name(group_name)
        if grp is None:
            await ctx.send(
                embed=discord.Embed(
                    title="Group Not Found",
                    description=f"No server group named `{group_name.strip()}` was found.",
                    color=discord.Color.red(),
                )
            )
            return

        primary_id = grp["primary_guild_id"]
        if primary_id == guild.id:
            await ctx.send(
                embed=discord.Embed(
                    title="Invalid Request",
                    description="A server cannot join its own group.",
                    color=discord.Color.red(),
                )
            )
            return

        if is_guild_blocked(primary_id, guild.id):
            await ctx.send(
                embed=discord.Embed(
                    title="Request Blocked",
                    description=(
                        f"This server is currently blocked from requesting to join "
                        f"**{discord.utils.escape_markdown(grp['group_name'])}**."
                    ),
                    color=discord.Color.red(),
                )
            )
            return

        if not is_server_active(primary_id):
            await ctx.send(
                embed=discord.Embed(
                    title="Primary Server Shut Down",
                    description=(
                        f"Group **{discord.utils.escape_markdown(grp['group_name'])}** is currently "
                        "not accepting join requests because its Primary server is shut down."
                    ),
                    color=discord.Color.orange(),
                )
            )
            return

        existing_pending = get_pending_request_for_pair(guild.id, primary_id)
        if existing_pending is not None:
            await ctx.send(
                embed=discord.Embed(
                    title="Request Already Pending",
                    description=(
                        f"A join request (`#{existing_pending['id']}`) is already pending for "
                        f"**{discord.utils.escape_markdown(grp['group_name'])}**."
                    ),
                    color=discord.Color.orange(),
                )
            )
            return

        # Pre-check 4: Warn & confirm if local DB already has registered players
        if db_exists(guild.id):
            with db_connection(guild.id) as (_conn, cursor):
                cursor.execute("SELECT COUNT(*) FROM players")
                local_players = int(cursor.fetchone()[0])
            if local_players > 0:
                warn_embed = discord.Embed(
                    title="Existing Local Elo Data Detected",
                    description=(
                        f"This server currently has **{plural(local_players, 'registered player')}** in its "
                        "local database.\n"
                        f"If approved into **{discord.utils.escape_markdown(grp['group_name'])}**, "
                        "this server will switch to the Primary server's Elo database & archives "
                        "(your local data will be hidden until you run `-group_leave`).\n\n"
                        f"Please react with {YES_EMOJI} to send the join request anyway, or {NO_EMOJI} to cancel within 5 minutes."
                    ),
                    color=discord.Color.orange(),
                )
                warn_msg = await ctx.send(embed=warn_embed)
                try:
                    await warn_msg.add_reaction(YES_EMOJI)
                    await warn_msg.add_reaction(NO_EMOJI)
                except discord.HTTPException:
                    await self._safe_edit_or_send(
                        ctx,
                        warn_msg,
                        embed=discord.Embed(
                            title="Missing Permissions",
                            description="EloBot needs the `Add Reactions` permission in this channel to confirm your join request.",
                            color=discord.Color.red(),
                        ),
                    )
                    return

                def check(reaction, user):
                    return (
                        user == ctx.author
                        and str(reaction.emoji) in (YES_EMOJI, NO_EMOJI)
                        and reaction.message.id == warn_msg.id
                    )

                try:
                    reaction, _ = await self.bot.wait_for("reaction_add", timeout=300.0, check=check)
                except asyncio.TimeoutError:
                    await self._remove_bot_reactions(warn_msg)
                    await self._safe_edit_or_send(
                        ctx,
                        warn_msg,
                        embed=discord.Embed(
                            title="Join Request Timed Out",
                            description="Confirmation timed out. No join request was sent.",
                            color=discord.Color.red(),
                        ),
                    )
                    return

                await self._remove_bot_reactions(warn_msg)
                if str(reaction.emoji) != YES_EMOJI:
                    await self._safe_edit_or_send(
                        ctx,
                        warn_msg,
                        embed=discord.Embed(
                            title="Join Request Canceled",
                            description="No join request was sent.",
                            color=discord.Color.red(),
                        ),
                    )
                    return

                # Re-validate auth, bot permissions, and state after the confirmation wait window
                if not self._is_still_local_admin(ctx):
                    await ctx.send(
                        embed=discord.Embed(
                            title="Permission Denied",
                            description="You no longer have the `Elo Bot Manager` role on this server.",
                            color=discord.Color.red(),
                        )
                    )
                    return
                me_now = getattr(guild, "me", None)
                if me_now is None or not getattr(me_now.guild_permissions, "manage_roles", False):
                    await ctx.send(
                        embed=discord.Embed(
                            title="Missing Bot Permission",
                            description=(
                                "EloBot no longer has the `Manage Roles` permission on this server. "
                                "Please grant `Manage Roles` and try again."
                            ),
                            color=discord.Color.red(),
                        )
                    )
                    return
                if is_linked_secondary(guild.id) or is_group_primary(guild.id):
                    await ctx.send(
                        embed=discord.Embed(
                            title="Join Request Aborted",
                            description="This server's group membership changed while waiting for confirmation.",
                            color=discord.Color.red(),
                        )
                    )
                    return
                grp = get_group_by_primary(primary_id)
                if grp is None:
                    await ctx.send(
                        embed=discord.Embed(
                            title="Group No Longer Exists",
                            description="The target server group was disbanded while waiting for confirmation.",
                            color=discord.Color.red(),
                        )
                    )
                    return
                if not is_server_active(primary_id):
                    await ctx.send(
                        embed=discord.Embed(
                            title="Primary Server Shut Down",
                            description="The target group's Primary server is currently shut down.",
                            color=discord.Color.orange(),
                        )
                    )
                    return
                if is_guild_blocked(primary_id, guild.id):
                    await ctx.send(
                        embed=discord.Embed(
                            title="Request Blocked",
                            description=(
                                f"This server is blocked from requesting to join "
                                f"**{discord.utils.escape_markdown(grp['group_name'])}**."
                            ),
                            color=discord.Color.red(),
                        )
                    )
                    return
                if get_pending_request_for_pair(guild.id, primary_id) is not None:
                    await ctx.send(
                        embed=discord.Embed(
                            title="Request Already Pending",
                            description="A pending join request already exists for this group.",
                            color=discord.Color.orange(),
                        )
                    )
                    return

        primary_guild = self.bot.get_guild(primary_id) if self.bot else None
        req_channel = (
            primary_guild.get_channel(grp["request_channel_id"])
            if primary_guild is not None
            else None
        )
        if req_channel is None:
            await ctx.send(
                embed=discord.Embed(
                    title="Primary Channel Unavailable",
                    description=(
                        "Could not reach the group's approval channel on the Primary server. "
                        "Please ask the Primary server admin to check `-group_channel`."
                    ),
                    color=discord.Color.red(),
                )
            )
            return

        try:
            req = create_group_request(guild.id, primary_id, ctx.author.id)
        except ValueError as exc:
            await ctx.send(
                embed=discord.Embed(
                    title="Cannot Send Join Request",
                    description=str(exc),
                    color=discord.Color.red(),
                )
            )
            return
        manager_role = discord.utils.get(primary_guild.roles, name="Elo Bot Manager")
        ping_text = manager_role.mention if manager_role is not None else ""

        approval_embed = discord.Embed(
            title=f"Server Group Join Request #{req['id']}",
            description=(
                f"Server **{discord.utils.escape_markdown(guild.name)}** (`{guild.id}`) "
                f"requests to join **{discord.utils.escape_markdown(grp['group_name'])}**."
            ),
            color=discord.Color.blurple(),
        )
        approval_embed.add_field(
            name="Requested By",
            value=f"{ctx.author.mention} (`{ctx.author.id}`)",
            inline=True,
        )
        approval_embed.add_field(
            name="Members",
            value=str(getattr(guild, "member_count", "Unknown")),
            inline=True,
        )
        approval_embed.add_field(
            name="Expires",
            value=f"<t:{req['expires_at']}:R>",
            inline=True,
        )
        approval_embed.set_footer(
            text=f"Request ID: {req['id']} | Use buttons or -group_approve {req['id']} / -group_deny {req['id']}"
        )

        try:
            sent_msg = await req_channel.send(
                content=ping_text or None,
                embed=approval_embed,
                view=build_group_approval_view(req["id"]),
                allowed_mentions=discord.AllowedMentions(roles=True),
            )
        except Exception as exc:
            logger.exception(
                "Failed to post group join request #%s to channel %s",
                req["id"], req_channel.id,
            )
            transition_group_request(
                req["id"],
                "canceled",
                require_unexpired=False,
            )
            await ctx.send(
                embed=discord.Embed(
                    title="Failed to Send Join Request",
                    description=(
                        "Could not deliver the approval message to the Primary server's "
                        "request channel (check bot permissions there).\n"
                        "Your request was canceled automatically so you can retry once fixed."
                    ),
                    color=discord.Color.red(),
                )
            )
            return

        set_group_request_message(req["id"], req_channel.id, sent_msg.id)
        # Guard against a race where the request was handled/canceled/expired
        # while req_channel.send() was in flight (before message_id was persisted).
        latest_req = get_group_request(req["id"])
        if latest_req is not None and latest_req["status"] != "pending":
            await self._disable_request_message(
                latest_req,
                status_title=f"Join Request #{req['id']} ({latest_req['status'].title()})",
                status_note=f"Request `#{req['id']}` was already handled (`{latest_req['status']}`).",
                color=discord.Color.light_grey(),
                fallback_message=sent_msg,
            )

        await ctx.send(
            embed=discord.Embed(
                title="Join Request Sent",
                description=(
                    f"Request `#{req['id']}` has been sent to group "
                    f"**{discord.utils.escape_markdown(grp['group_name'])}**.\n"
                    f"Expires <t:{req['expires_at']}:R>."
                ),
                color=discord.Color.green(),
            )
        )

    # ------------------------------------------------------------------
    # Text approval / denial commands
    # ------------------------------------------------------------------

    @staticmethod
    def _is_valid_sqlite_id(value: int) -> bool:
        return 1 <= value <= (1 << 63) - 1

    @commands.command(
        name="group_approve",
        help="Approve a pending server group join request by Request ID (Primary admin only).",
    )
    @commands.check(is_local_admin)
    async def group_approve(self, ctx: commands.Context, request_id: int) -> None:
        if ctx.guild is None:
            return
        if not self._is_valid_sqlite_id(request_id):
            await ctx.send(
                embed=discord.Embed(
                    title="Invalid Request ID",
                    description="Request ID must be a positive integer.",
                    color=discord.Color.red(),
                )
            )
            return
        if not is_group_primary(ctx.guild.id):
            await ctx.send(
                embed=discord.Embed(
                    title="Not a Group Primary",
                    description="Only a group's Primary server can approve join requests.",
                    color=discord.Color.red(),
                )
            )
            return
        ok, msg = await self.process_request_decision(
            "approve",
            request_id,
            actor_guild_id=ctx.guild.id,
            actor_user_id=ctx.author.id,
        )
        await ctx.send(
            embed=discord.Embed(
                title="Request Approved" if ok else "Approval Failed",
                description=msg,
                color=discord.Color.green() if ok else discord.Color.red(),
            )
        )

    @commands.command(
        name="group_deny",
        help="Deny a pending server group join request by Request ID (Primary admin only).",
    )
    @commands.check(is_local_admin)
    async def group_deny(self, ctx: commands.Context, request_id: int) -> None:
        if ctx.guild is None:
            return
        if not self._is_valid_sqlite_id(request_id):
            await ctx.send(
                embed=discord.Embed(
                    title="Invalid Request ID",
                    description="Request ID must be a positive integer.",
                    color=discord.Color.red(),
                )
            )
            return
        if not is_group_primary(ctx.guild.id):
            await ctx.send(
                embed=discord.Embed(
                    title="Not a Group Primary",
                    description="Only a group's Primary server can deny join requests.",
                    color=discord.Color.red(),
                )
            )
            return
        ok, msg = await self.process_request_decision(
            "deny",
            request_id,
            actor_guild_id=ctx.guild.id,
            actor_user_id=ctx.author.id,
        )
        await ctx.send(
            embed=discord.Embed(
                title="Request Denied" if ok else "Deny Failed",
                description=msg,
                color=discord.Color.orange() if ok else discord.Color.red(),
            )
        )

    # ------------------------------------------------------------------
    # Anti-spam blocklist commands
    # ------------------------------------------------------------------

    @commands.command(
        name="group_block",
        help="Block a server ID from requesting to join your group (Primary admin only).",
    )
    @commands.check(is_local_admin)
    async def group_block(self, ctx: commands.Context, server_id: int) -> None:
        if ctx.guild is None:
            return
        if not self._is_valid_sqlite_id(server_id):
            await ctx.send(
                embed=discord.Embed(
                    title="Invalid Server ID",
                    description="Server ID must be a valid positive Discord server ID.",
                    color=discord.Color.red(),
                )
            )
            return
        if not is_group_primary(ctx.guild.id):
            await ctx.send(
                embed=discord.Embed(
                    title="Not a Group Primary",
                    description="Only a group's Primary server can manage its blocklist.",
                    color=discord.Color.red(),
                )
            )
            return
        if server_id in get_linked_guild_ids(ctx.guild.id):
            await ctx.send(
                embed=discord.Embed(
                    title="Server Is Currently Linked",
                    description=(
                        f"{self._guild_label(server_id)} is currently linked to this group. "
                        f"Run `-group_kick {server_id}` first before blocking it."
                    ),
                    color=discord.Color.red(),
                )
            )
            return
        try:
            auto_denied = block_guild(
                ctx.guild.id, server_id, handled_by=ctx.author.id
            )
        except ValueError as exc:
            await ctx.send(
                embed=discord.Embed(
                    title="Cannot Block Server",
                    description=str(exc),
                    color=discord.Color.red(),
                )
            )
            return

        grp = get_group_by_primary(ctx.guild.id)
        group_name = grp["group_name"] if grp else f"Group {ctx.guild.id}"
        for req in auto_denied:
            await self._disable_request_message(
                req,
                status_title=f"Join Request #{req['id']} Denied & Blocked",
                status_note=(
                    f"{self._guild_label(server_id)} was blocked by <@{ctx.author.id}>."
                ),
                color=discord.Color.red(),
            )
            await self._notify_requester_dm(
                req["requester_user_id"],
                discord.Embed(
                    title="Server Group Request Denied",
                    description=(
                        f"Your request (`#{req['id']}`) to link {self._guild_label(server_id)} "
                        f"to group **{discord.utils.escape_markdown(group_name)}** was **denied and blocked**."
                    ),
                    color=discord.Color.red(),
                ),
            )

        extra = (
            f"\nAuto-denied **{plural(len(auto_denied), 'pending request')}** from this server."
            if auto_denied
            else ""
        )
        await ctx.send(
            embed=discord.Embed(
                title="Server Blocked",
                description=f"{self._guild_label(server_id)} has been blocked from joining this group.{extra}",
                color=discord.Color.green(),
            )
        )

    @commands.command(
        name="group_unblock",
        help="Unblock a previously blocked server ID (Primary admin only).",
    )
    @commands.check(is_local_admin)
    async def group_unblock(self, ctx: commands.Context, server_id: int) -> None:
        if ctx.guild is None:
            return
        if not self._is_valid_sqlite_id(server_id):
            await ctx.send(
                embed=discord.Embed(
                    title="Invalid Server ID",
                    description="Server ID must be a valid positive Discord server ID.",
                    color=discord.Color.red(),
                )
            )
            return
        if not is_group_primary(ctx.guild.id):
            await ctx.send(
                embed=discord.Embed(
                    title="Not a Group Primary",
                    description="Only a group's Primary server can manage its blocklist.",
                    color=discord.Color.red(),
                )
            )
            return
        removed = unblock_guild(ctx.guild.id, server_id)
        if not removed:
            await ctx.send(
                embed=discord.Embed(
                    title="Not Blocked",
                    description=f"Server `{server_id}` is not on this group's blocklist.",
                    color=discord.Color.orange(),
                )
            )
            return
        await ctx.send(
            embed=discord.Embed(
                title="Server Unblocked",
                description=f"{self._guild_label(server_id)} has been unblocked.",
                color=discord.Color.green(),
            )
        )

    @commands.command(
        name="group_blocks",
        help="List all servers blocked from joining your group (Primary admin only).",
    )
    @commands.check(is_local_admin)
    async def group_blocks(self, ctx: commands.Context) -> None:
        if ctx.guild is None:
            return
        if not is_group_primary(ctx.guild.id):
            await ctx.send(
                embed=discord.Embed(
                    title="Not a Group Primary",
                    description="Only a group's Primary server has a blocklist.",
                    color=discord.Color.red(),
                )
            )
            return
        blocked = list_blocked_guilds(ctx.guild.id)
        if not blocked:
            desc = "*No servers are currently blocked.*"
        else:
            lines = [
                f"- {self._guild_label(bid)} (blocked <t:{ts}:R>)"
                for bid, ts in blocked
            ]
            desc = self._truncate_lines(lines, 4096)
        await ctx.send(
            embed=discord.Embed(
                title="Group Blocklist",
                description=desc,
                color=discord.Color.blurple(),
            )
        )

    # ------------------------------------------------------------------
    # Leave / Kick / Info commands
    # ------------------------------------------------------------------

    @commands.command(
        name="group_leave",
        help="Leave the server group this server is currently linked to (admin only).",
    )
    @commands.check(is_local_admin)
    async def group_leave(self, ctx: commands.Context) -> None:
        if ctx.guild is None:
            return
        if not is_linked_secondary(ctx.guild.id):
            await ctx.send(
                embed=discord.Embed(
                    title="Not Linked",
                    description="This server is not linked to any server group.",
                    color=discord.Color.red(),
                )
            )
            return

        grp = get_group_for_guild(ctx.guild.id)
        gname = grp["group_name"] if grp else "Unknown Group"
        primary_id = grp["primary_guild_id"] if grp else None
        unlink_guild_from_group(ctx.guild.id)
        self._cancel_pending_reports(ctx.guild.id)
        lb_cache_invalidate(ctx.guild.id)
        if primary_id is not None:
            lb_cache_invalidate(primary_id)
        cleanup_ok = await self._run_cleanup_secondary(ctx.guild.id, db_guild_id=primary_id)
        cleanup_note = (
            "Bot-created league roles have been cleaned up and this server is now Standalone."
            if cleanup_ok
            else (
                "This server is now Standalone, but some league roles could not be cleaned up "
                "(check bot `Manage Roles` permission / role hierarchy)."
            )
        )

        await ctx.send(
            embed=discord.Embed(
                title="Left Server Group",
                description=(
                    f"This server has left **{discord.utils.escape_markdown(gname)}**.\n"
                    f"{cleanup_note}"
                ),
                color=discord.Color.green(),
            )
        )

    @commands.command(
        name="group_kick",
        help="Remove a linked server from your group (Primary admin only). Usage: -group_kick <server_id>",
    )
    @commands.check(is_local_admin)
    async def group_kick(self, ctx: commands.Context, server_id: int) -> None:
        if ctx.guild is None:
            return
        if not is_group_primary(ctx.guild.id):
            await ctx.send(
                embed=discord.Embed(
                    title="Not a Group Primary",
                    description="Only a group's Primary server can kick linked servers.",
                    color=discord.Color.red(),
                )
            )
            return

        linked = get_linked_guild_ids(ctx.guild.id)
        if server_id not in linked:
            await ctx.send(
                embed=discord.Embed(
                    title="Server Not Linked",
                    description=f"Server `{server_id}` is not linked to this group.",
                    color=discord.Color.red(),
                )
            )
            return

        unlink_guild_from_group(server_id)
        self._cancel_pending_reports(server_id)
        lb_cache_invalidate(server_id)
        lb_cache_invalidate(ctx.guild.id)
        cleanup_ok = await self._run_cleanup_secondary(server_id, db_guild_id=ctx.guild.id)
        cleanup_note = (
            "and its bot-created league roles were cleaned up."
            if cleanup_ok
            else (
                "but some league roles could not be cleaned up on that server "
                "(check bot `Manage Roles` permission / role hierarchy there)."
            )
        )

        await ctx.send(
            embed=discord.Embed(
                title="Server Kicked From Group",
                description=(
                    f"{self._guild_label(server_id)} has been unlinked from this group "
                    f"{cleanup_note}"
                ),
                color=discord.Color.green(),
            )
        )

    @commands.command(
        name="group_info",
        help="Show server group details for this server (admin only).",
    )
    @commands.check(is_admin)
    async def group_info(self, ctx: commands.Context) -> None:
        if ctx.guild is None:
            return
        grp = get_group_for_guild(ctx.guild.id)
        if grp is None:
            await ctx.send(
                embed=discord.Embed(
                    title="Server Group Info",
                    description=(
                        "This server is **Standalone** (not part of any server group).\n"
                        "Use `-group_create <name> <#channel>` to start a group, or "
                        "`-group_join <name>` to join an existing one."
                    ),
                    color=discord.Color.blue(),
                )
            )
            return

        primary_id = grp["primary_guild_id"]
        linked_ids = get_linked_guild_ids(primary_id)
        role_label = "Primary" if ctx.guild.id == primary_id else "Linked Secondary"

        embed = discord.Embed(
            title=f"Server Group - {grp['group_name']}",
            color=discord.Color.blurple(),
        )
        embed.add_field(name="Group Role", value=role_label, inline=True)
        embed.add_field(name="Primary Server", value=self._guild_label(primary_id), inline=True)

        if ctx.guild.id == primary_id:
            ch = ctx.guild.get_channel(grp["request_channel_id"])
            ch_val = ch.mention if ch is not None else f"`{grp['request_channel_id']}`"
            embed.add_field(name="Request Channel", value=ch_val, inline=True)
            pending = list_pending_requests_for_primary(primary_id)
            embed.add_field(name="Pending Requests", value=str(len(pending)), inline=True)

        if linked_ids:
            lines = [
                f"- {self._guild_label(lid)} ({'Active' if is_server_active(lid) else 'Shut down'})"
                for lid in linked_ids
            ]
            linked_val = self._truncate_lines(lines, 1024)
        else:
            linked_val = "*None yet.*"
        embed.add_field(
            name=f"Linked Servers ({len(linked_ids)})",
            value=linked_val,
            inline=False,
        )
        await ctx.send(embed=embed)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ServerGroupsCog(bot))
