"""Shared helpers and league-task tracking for all Roles sub-cogs."""

from __future__ import annotations

import asyncio

import discord
from discord.ext import commands

from config import PRIVATE_GUILD_ID, YES_EMOJI, NO_EMOJI
from db.elo_db import db_connection
from db.server_control_db import (
    add_pending_primary_strip_roles,
    get_server_league_roles,
    get_server_state,
    remove_pending_primary_strip_roles,
    resolve_canonical_guild_id,
)
from utils import (
    get_league_announce_channel_ids,
    get_leagues,
    get_leagues_for_guild,
    is_special_check_error,
    pick_league_name_for_elo,
    pick_league_role_id_for_elo,
    sync_league_roles,
)


LeagueRow = tuple[str, int | None, int | None, str, str, int | None, int]


class RolesBaseCog(commands.Cog):
    """Base class: league task tracking + all formatting/query helpers."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._fallback_pending_league_task: dict[int, asyncio.Event] = {}
        self._fallback_pending_league_owner: dict[int, int] = {}

    @property
    def _pending_league_task(self) -> dict[int, asyncio.Event]:
        if self.bot is not None:
            store = getattr(self.bot, "_shared_pending_league_tasks", None)
            if store is None:
                store = {}
                setattr(self.bot, "_shared_pending_league_tasks", store)
            return store
        return self._fallback_pending_league_task

    @property
    def _pending_league_owner(self) -> dict[int, int]:
        if self.bot is not None:
            store = getattr(self.bot, "_shared_pending_league_owners", None)
            if store is None:
                store = {}
                setattr(self.bot, "_shared_pending_league_owners", store)
            return store
        return self._fallback_pending_league_owner

    # ------------------------------------------------------------------
    # Error handler
    # ------------------------------------------------------------------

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

    # ------------------------------------------------------------------
    # League task helpers
    # ------------------------------------------------------------------

    def _resolve_primary_guild(self, ctx: commands.Context) -> discord.Guild | None:
        """Return the group's Primary guild, or None if linked Primary is unreachable."""
        cid = resolve_canonical_guild_id(ctx.guild.id)
        if cid == ctx.guild.id:
            return ctx.guild
        if self.bot is not None and hasattr(self.bot, "get_guild"):
            return self.bot.get_guild(cid)
        return None

    def _is_guild_active_for_role_sync(self, guild_id: int) -> bool:
        """Return False if guild_id is explicitly shut down in server_state.

        PRIVATE_GUILD_ID is always active. Unseeded guilds (no server_state row)
        default to True here to keep standalone unit tests backward-compatible.
        """
        if int(guild_id) == PRIVATE_GUILD_ID:
            return True
        state = get_server_state(guild_id)
        return True if state is None else bool(state["is_active"])

    def _queue_deferred_primary_role_cleanup(
        self,
        primary_guild_id: int,
        new_leagues: list[LeagueRow],
    ) -> bool:
        """Queue removed Primary role IDs for /start cleanup if Primary is shut down.

        Returns True if Primary is shut down (cleanup deferred), False otherwise.
        """
        if self._is_guild_active_for_role_sync(primary_guild_id):
            return False
        old_role_ids = {
            row[5] for row in get_leagues(primary_guild_id) if row[5] is not None
        }
        new_role_ids = {row[5] for row in new_leagues if row[5] is not None}
        removed = old_role_ids - new_role_ids
        if removed:
            add_pending_primary_strip_roles(primary_guild_id, removed)
        if new_role_ids:
            remove_pending_primary_strip_roles(primary_guild_id, new_role_ids)
        return True

    async def _send_primary_unavailable(self, ctx: commands.Context) -> None:
        await ctx.send(
            embed=discord.Embed(
                title="Primary Server Unavailable",
                description=(
                    "Could not resolve the group's primary server right now. "
                    "Please retry from the primary server."
                ),
                color=discord.Color.red(),
            )
        )

    def _league_task_key(self, ctx: commands.Context) -> int:
        return resolve_canonical_guild_id(ctx.guild.id)

    def _try_begin_league_task(self, ctx: commands.Context) -> asyncio.Event | None:
        key = self._league_task_key(ctx)
        if key in self._pending_league_task:
            return None
        ev = asyncio.Event()
        self._pending_league_task[key] = ev
        self._pending_league_owner[key] = ctx.author.id
        return ev

    def _end_league_task(
        self, ctx: commands.Context, *, cancel_event: asyncio.Event | None = None
    ) -> None:
        if cancel_event is not None:
            for k, ev in list(self._pending_league_task.items()):
                if ev is cancel_event:
                    self._pending_league_task.pop(k, None)
                    self._pending_league_owner.pop(k, None)
                    return
            return
        key = self._league_task_key(ctx)
        self._pending_league_task.pop(key, None)
        self._pending_league_owner.pop(key, None)

    # ------------------------------------------------------------------
    # Reaction helper
    # ------------------------------------------------------------------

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
    # Formatting helpers
    # ------------------------------------------------------------------

    def _parse_league_name(self, name_raw: str) -> str:
        return (
            name_raw.replace("_", " ")
            if len(name_raw) >= 2 and "_" in name_raw
            else name_raw
        )

    def _format_league_display(
        self,
        role_by_id: dict[int, discord.Role],
        name: str,
        role_id: int | None,
    ) -> str:
        role = role_by_id.get(role_id) if role_id else None
        return role.mention if role else f"`{name}`"

    def _format_role_members(
        self, role: discord.Role | None, *, max_mentions: int = 25
    ) -> tuple[str, int]:
        if role is None:
            return "*Role not found.*", 0
        members = list(role.members)
        count = len(members)
        if count == 0:
            return "*No players in this league.*", 0
        mentions = [m.mention for m in members[:max_mentions]]
        extra = count - len(mentions)
        if extra > 0:
            mentions.append(f"*…and {extra} more*")
        return " ".join(mentions), count

    def _format_range(
        self,
        min_elo: int | None,
        max_elo: int | None,
        min_kind: str,
        max_kind: str,
    ) -> str:
        if min_kind == "l":
            return f"Lower - {max_elo}"
        if max_kind == "h":
            return f"{min_elo} - Higher"
        return f"{min_elo} - {max_elo}"

    def _effective_range(
        self,
        min_elo: int | None,
        max_elo: int | None,
        min_kind: str,
        max_kind: str,
    ) -> tuple[int, int]:
        low = -(10**18) if min_kind == "l" else int(min_elo)  # type: ignore[arg-type]
        high = 10**18 if max_kind == "h" else int(max_elo)  # type: ignore[arg-type]
        return low, high

    def _format_member_mentions_from_ids(
        self,
        user_ids: list[int],
        *,
        max_mentions: int | None = 25,
        one_per_line: bool = False,
        comma_wrap_every: int | None = None,
    ) -> tuple[str, int]:
        count = len(user_ids)
        if count == 0:
            return "*No players in this league.*", 0

        limit = count if max_mentions is None else min(max_mentions, count)
        slice_ids = user_ids[:limit]
        extra = count - len(slice_ids)

        if comma_wrap_every is not None and comma_wrap_every > 0:
            lines: list[str] = []
            for i in range(0, len(slice_ids), comma_wrap_every):
                chunk = slice_ids[i : i + comma_wrap_every]
                lines.append(", ".join(f"<@{uid}>" for uid in chunk))
            text = "\n".join(lines)
            if extra > 0:
                text += f"\n*…and {extra} more*"
            return text, count

        mentions = [f"<@{user_id}>" for user_id in slice_ids]
        if extra > 0:
            mentions.append(f"*…and {extra} more*")
        sep = "\n" if one_per_line else " "
        return sep.join(mentions), count

    def _format_guild_member_entries(
        self,
        guild: discord.Guild,
        user_ids: list[int],
        name_by_id: dict[int, str],
        *,
        max_mentions: int | None = 25,
        comma_wrap_every: int | None = None,
    ) -> tuple[str, int]:
        """Format players for a league roster without @unknown-user mentions.

        Members present in *guild* render as mentions; cross-server players who
        are not in *guild* render as bold escaped display names.
        """
        count = len(user_ids)
        if count == 0:
            return "*No players in this league.*", 0

        limit = count if max_mentions is None else min(max_mentions, count)
        slice_ids = user_ids[:limit]
        extra = count - len(slice_ids)

        def _fmt(uid: int) -> str:
            member = guild.get_member(uid) if hasattr(guild, "get_member") else None
            if member is not None:
                return f"<@{uid}>"
            pname = name_by_id.get(uid)
            if pname:
                return f"**{discord.utils.escape_markdown(pname)}**"
            return f"**User {uid}**"

        if comma_wrap_every is not None and comma_wrap_every > 0:
            lines: list[str] = []
            for i in range(0, len(slice_ids), comma_wrap_every):
                chunk = slice_ids[i : i + comma_wrap_every]
                lines.append(", ".join(_fmt(uid) for uid in chunk))
            text = "\n".join(lines)
            if extra > 0:
                text += f"\n*...and {extra} more*"
            return text, count

        entries = [_fmt(uid) for uid in slice_ids]
        if extra > 0:
            entries.append(f"*...and {extra} more*")
        return " ".join(entries), count

    def _population_notes_suffix(self, pop_stats: list[tuple[int, str]]) -> str:
        if not pop_stats:
            return "\n- Most populated: -\n- Least populated: -"
        most = max(pop_stats, key=lambda x: x[0])
        least = min(pop_stats, key=lambda x: x[0])
        lines = f"\n- Most populated: {most[1]} (**{most[0]}**)"
        if most[1] == least[1]:
            lines += "\n- Least populated: -"
        else:
            lines += f"\n- Least populated: {least[1]} (**{least[0]}**)"
        return lines

    def _league_announce_channels_lines(self, guild: discord.Guild) -> list[str]:
        ids = get_league_announce_channel_ids(guild.id)
        if not ids:
            return ["*None configured.*"]
        out: list[str] = []
        for cid in ids:
            ch = guild.get_channel(cid)
            if isinstance(ch, discord.TextChannel):
                out.append(f"- {ch.mention} (`{ch.name}`)")
            else:
                out.append(f"- Unknown or deleted channel (ID `{cid}`)")
        return out

    def _leagues_matching_name_query(
        self,
        leagues: list[LeagueRow],
        query: str,
    ) -> list[LeagueRow]:
        q = query.strip().lower()
        if not q:
            return []
        return [row for row in leagues if q in row[0].lower()]

    def _leagues_author_header_and_footer(
        self,
        ctx: commands.Context,
        guild: discord.Guild,
        leagues: list[LeagueRow],
    ) -> tuple[str, str | None]:
        role_by_id = {r.id: r for r in guild.roles}
        with db_connection(guild.id) as (conn, cursor):
            cursor.execute(
                "SELECT elo, games_won, games_lost FROM players WHERE id=?",
                (str(ctx.author.id),),
            )
            row = cursor.fetchone()

        if not row:
            header = f"**Your league:** - *({ctx.author.display_name} is not registered)*"
            footer = (
                "*Register with `-register <name>` to get a league by Elo after you "
                "play matches.*"
            )
            return header, footer

        elo, gw, gl = int(row[0]), int(row[1]), int(row[2])
        if gw + gl <= 0:
            header = "**Your league:** - *(no wins or losses yet)*"
            footer = (
                "*Play at least one set (record a win or loss) to be placed into a "
                "league by Elo.*"
            )
            return header, footer

        lname = pick_league_name_for_elo(leagues, elo)
        if lname is None:
            header = "**Your league:** - *(Elo is outside every configured range)*"
            footer = (
                "*Your Elo does not fall into any league bracket yet.*"
            )
            return header, footer

        matched_rid = next(
            (rid for (n, _mi, _ma, _mik, _mak, rid, _d) in leagues if n.casefold() == lname.casefold()),
            None,
        )
        role = role_by_id.get(matched_rid) if matched_rid else None
        lab = role.mention if role else f"**{discord.utils.escape_markdown(lname)}**"
        header = f"**Your league:** {lab}"
        return header, None

    def _get_registered_players_grouped_by_league_name(
        self,
        guild_id: int,
        leagues: list[LeagueRow],
    ) -> tuple[dict[str, list[int]], dict[int, str]]:
        """Group active registered players by league name (casefolded) and return name_by_id."""
        grouped: dict[str, list[int]] = {}
        name_by_id: dict[int, str] = {}
        if not leagues:
            return grouped, name_by_id

        with db_connection(guild_id) as (_conn, cursor):
            cursor.execute("SELECT id, name, elo, games_won, games_lost FROM players")
            rows = cursor.fetchall()

        for player_id_raw, pname, elo_raw, gw_raw, gl_raw in rows:
            try:
                player_id = int(player_id_raw)
                elo = int(elo_raw)
                gw = int(gw_raw)
                gl = int(gl_raw)
            except Exception:
                continue
            if pname:
                name_by_id[player_id] = str(pname)
            if gw + gl <= 0:
                continue
            lname = pick_league_name_for_elo(leagues, elo)
            if lname is None:
                continue
            grouped.setdefault(lname.casefold(), []).append(player_id)

        for key in grouped:
            grouped[key].sort()
        return grouped, name_by_id

    def _get_registered_players_grouped_by_target_league(
        self,
        guild: discord.Guild,
        leagues: list[LeagueRow],
    ) -> dict[int, list[int]]:
        role_by_id: dict[int, discord.Role] = {r.id: r for r in guild.roles}
        effective_leagues = [
            (name, min_elo, max_elo, min_kind, max_kind, role_id)
            for (name, min_elo, max_elo, min_kind, max_kind, role_id, _disc) in leagues
            if role_id is not None and role_id in role_by_id
        ]
        grouped: dict[int, list[int]] = {}
        if not effective_leagues:
            return grouped

        with db_connection(guild.id) as (conn, cursor):
            cursor.execute("SELECT id, elo, games_won, games_lost FROM players")
            rows = cursor.fetchall()

        for player_id_raw, elo_raw, gw_raw, gl_raw in rows:
            try:
                player_id = int(player_id_raw)
                elo = int(elo_raw)
                gw = int(gw_raw)
                gl = int(gl_raw)
            except Exception:
                continue
            if gw + gl <= 0:
                continue
            role_id = pick_league_role_id_for_elo(effective_leagues, elo)
            if role_id is None:
                continue
            grouped.setdefault(role_id, []).append(player_id)

        for role_id in grouped:
            grouped[role_id].sort()
        return grouped

    def _format_league_apply_delta(
        self,
        added: list[tuple[int, int]],
        removed: list[tuple[int, int]],
        *,
        role_id_to_label: dict[int, str] | None = None,
        display_guild: discord.Guild | None = None,
        player_names: dict[int, str] | None = None,
    ) -> str:
        def _fmt_role(rid: int) -> str:
            if role_id_to_label is not None and rid in role_id_to_label:
                return role_id_to_label[rid]
            return f"<@&{rid}>"

        def _fmt_user(uid: int) -> str:
            if display_guild is not None:
                get_member = getattr(display_guild, "get_member", None)
                if callable(get_member) and get_member(uid) is None:
                    fallback = (player_names or {}).get(uid) or f"User {uid}"
                    return f"**{discord.utils.escape_markdown(fallback)}**"
            return f"<@{uid}>"

        lines_added: list[str] = []
        if added:
            for uid, rid in sorted(added, key=lambda x: (x[0], x[1])):
                lines_added.append(f"{_fmt_user(uid)} -> {_fmt_role(rid)}")

        lines_removed: list[str] = []
        if removed:
            by_user: dict[int, list[int]] = {}
            for uid, rid in removed:
                by_user.setdefault(uid, []).append(rid)
            for uid in sorted(by_user.keys()):
                rids = sorted(set(by_user[uid]))
                roles_part = " ".join(_fmt_role(r) for r in rids)
                lines_removed.append(f"{_fmt_user(uid)}: {roles_part}")

        sec1 = "**Players who received a league role:**\n" + (
            "\n".join(lines_added) if lines_added else "*None.*"
        )
        sec2 = "**Players who had a league role removed:**\n" + (
            "\n".join(lines_removed) if lines_removed else "*None.*"
        )
        text = f"{sec1}\n\n{sec2}"
        if len(text) > 3500:
            text = text[:3500] + "\n*(truncated...)*"
        return text

    def _count_registered_players_with_league_roles(
        self, guild: discord.Guild, league_role_ids: set[int]
    ) -> int:
        if not league_role_ids:
            return 0
        with db_connection(guild.id) as (conn, cursor):
            cursor.execute("SELECT id FROM players")
            player_rows = cursor.fetchall()
        registered_ids: set[int] = set()
        for (player_id_raw,) in player_rows:
            try:
                registered_ids.add(int(player_id_raw))
            except Exception:
                continue
        count = 0
        for player_id in registered_ids:
            member = guild.get_member(player_id)
            if member is None:
                continue
            if any(role.id in league_role_ids for role in member.roles):
                count += 1
        return count

    async def _apply_leagues(
        self,
        guild: discord.Guild,
        *,
        mark_populated_leagues_discovered: bool = False,
        display_guild: discord.Guild | None = None,
    ) -> tuple[int, int, list[str], str]:
        leagues = get_leagues(guild.id)
        if self._is_guild_active_for_role_sync(guild.id):
            updated, missing_from_db, added_log, removed_log = await sync_league_roles(
                guild, silent=True
            )
        else:
            updated, missing_from_db, added_log, removed_log = 0, [], [], []

        grouped = self._get_registered_players_grouped_by_target_league(guild, leagues)
        assigned_count = sum(len(user_ids) for user_ids in grouped.values())

        if mark_populated_leagues_discovered:
            role_ids_to_discover = {
                rid
                for rid, user_ids in grouped.items()
                if rid is not None and len(user_ids) >= 1
            }
            names_to_discover = sorted(
                {
                    row[0]
                    for row in leagues
                    if row[5] in role_ids_to_discover
                }
            )
            if names_to_discover:
                with db_connection(guild.id) as (conn, cursor):
                    cursor.executemany(
                        "UPDATE leagues SET discovered=1 WHERE name=?",
                        [(lname,) for lname in names_to_discover],
                    )
                    conn.commit()

        role_id_to_label: dict[int, str] | None = None
        if display_guild is not None and display_guild.id != guild.id:
            sec_roles_by_id = {r.id: r for r in getattr(display_guild, "roles", [])}
            mapped = {
                row["league_name"].casefold(): row["role_id"]
                for row in get_server_league_roles(display_guild.id)
            }
            role_id_to_label = {}
            for row in leagues:
                lname, primary_rid = row[0], row[5]
                if primary_rid is None:
                    continue
                local_rid = mapped.get(lname.casefold())
                if local_rid is not None and local_rid in sec_roles_by_id:
                    role_id_to_label[primary_rid] = f"<@&{local_rid}>"
                else:
                    role_id_to_label[primary_rid] = (
                        f"**{discord.utils.escape_markdown(lname)}**"
                    )

        player_names: dict[int, str] | None = None
        if display_guild is not None and display_guild.id != guild.id and (added_log or removed_log):
            player_names = {}
            with db_connection(guild.id) as (_conn, cursor):
                cursor.execute("SELECT id, name FROM players")
                for pid_raw, pname in cursor.fetchall():
                    try:
                        player_names[int(pid_raw)] = str(pname)
                    except (TypeError, ValueError):
                        continue

        details = self._format_league_apply_delta(
            added_log,
            removed_log,
            role_id_to_label=role_id_to_label,
            display_guild=display_guild,
            player_names=player_names,
        )
        return updated, assigned_count, missing_from_db, details

    def _parse_league_lines(
        self,
        ctx: commands.Context,
        raw_lines: list[str],
        *,
        target_guild: discord.Guild | None = None,
    ) -> tuple[list[LeagueRow], list[str], list[str]]:
        guild = target_guild or ctx.guild
        bad_lines: list[str] = []
        missing_roles: list[str] = []
        leagues_to_store: list[LeagueRow] = []

        for ln in raw_lines:
            parts = ln.split()
            if len(parts) not in (3, 4):
                bad_lines.append(ln)
                continue

            if len(parts) == 3:
                name_raw, min_s, max_s = parts
                discovered = 0
            else:
                name_raw, min_s, max_s, disc_s = parts
                try:
                    discovered = int(disc_s)
                except ValueError:
                    bad_lines.append(ln)
                    continue
                if discovered not in (0, 1):
                    bad_lines.append(ln)
                    continue

            name = self._parse_league_name(name_raw)
            min_kind = "n"
            max_kind = "n"
            min_elo: int | None = None
            max_elo: int | None = None

            if min_s.lower() == "l":
                min_kind = "l"
                try:
                    max_elo = int(max_s)
                except ValueError:
                    bad_lines.append(ln)
                    continue
            elif max_s.lower() == "h":
                max_kind = "h"
                try:
                    min_elo = int(min_s)
                except ValueError:
                    bad_lines.append(ln)
                    continue
            else:
                try:
                    min_elo = int(min_s)
                    max_elo = int(max_s)
                except ValueError:
                    bad_lines.append(ln)
                    continue
                if min_elo > max_elo:
                    bad_lines.append(ln)
                    continue

            role = discord.utils.get(guild.roles, name=name)
            if not role:
                missing_roles.append(name)
                continue

            leagues_to_store.append(
                (name, min_elo, max_elo, min_kind, max_kind, role.id, discovered)
            )

        return leagues_to_store, bad_lines, missing_roles

    async def _ask_reply_number(
        self,
        ctx: commands.Context,
        prompt_embed: discord.Embed,
        *,
        min_value: int,
        max_value: int,
        timeout_s: float = 300.0,
        cancel_event: asyncio.Event | None = None,
    ) -> int | None:
        prompt_msg = await ctx.send(embed=prompt_embed)

        def check(m: discord.Message):
            return (
                m.author.id == ctx.author.id
                and m.channel.id == ctx.channel.id
                and m.reference is not None
                and m.reference.message_id == prompt_msg.id
            )

        message_task = asyncio.create_task(
            self.bot.wait_for("message", timeout=timeout_s, check=check)
        )
        cancel_task = (
            asyncio.create_task(cancel_event.wait())
            if cancel_event is not None
            else None
        )
        try:
            if cancel_task is None:
                reply: discord.Message = await message_task
            else:
                done, pending = await asyncio.wait(
                    {message_task, cancel_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for t in pending:
                    t.cancel()
                if (
                    cancel_task in done
                    and cancel_event is not None
                    and cancel_event.is_set()
                ):
                    await ctx.send(
                        embed=discord.Embed(
                            title="Canceled",
                            description="League task has been canceled.",
                            color=discord.Color.red(),
                        )
                    )
                    return None
                reply = message_task.result()
        except Exception:
            await ctx.send(
                embed=discord.Embed(
                    title="Timeout",
                    description="Timed out. Please try again.",
                    color=discord.Color.red(),
                )
            )
            return None

        try:
            n = int((reply.content or "").strip())
        except ValueError:
            await ctx.send(
                embed=discord.Embed(
                    title="Invalid Number",
                    description="Please reply with a valid number.",
                    color=discord.Color.red(),
                )
            )
            return None

        if n < min_value or n > max_value:
            await ctx.send(
                embed=discord.Embed(
                    title="Out of Range",
                    description=(
                        f"Please reply with a number between **{min_value}** and **{max_value}**."
                    ),
                    color=discord.Color.red(),
                )
            )
            return None

        return n