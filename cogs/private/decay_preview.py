"""Private read-only preview command for monthly Elo decay routing and messages.

Usage (PRIVATE_GUILD_ID only, admin only):
    -decay_preview <server_id>
    -decay_preview <server_id> last

Never mutates any database and never sends messages outside ctx.channel.
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass

import discord
from discord.ext import commands

from config import NO_EMOJI, YES_EMOJI
from db.elo_db import find_physical_db_path
from db.server_control_db import (
    get_group_decay_log_targets,
    get_group_guild_ids,
    get_local_decay_log_channel_info,
    get_server_state,
    resolve_canonical_guild_id,
)
from utils import PRIVATE_GUILD_ID, is_admin
from utils.elo_decay import (
    _step_back_one_month,
    apply_elo_decay_in_transaction,
    build_decay_summary_lines,
    build_inactive_decay_embeds,
    calculate_decayed_elo,
    chunk_decay_summary,
    post_decay_log,
    season_end_notice,
    two_months_before,
)
from utils.lb_archive import get_lb_root, read_leaderboard_rows
from utils.league import (
    _league_sort_key,
    pick_league_name_for_elo,
)
from utils.logger import bot_log
from utils.private_guard import is_private_allowed

_NO_MENTIONS = discord.AllowedMentions.none()


@dataclass
class _ChannelCheck:
    guild_id: int
    channel_id: int | None
    role_label: str
    source: str | None
    channel: discord.abc.GuildChannel | None
    status: str


@contextmanager
def _readonly_sqlite(db_path: str):
    """Open an existing SQLite database in strict read-only mode."""
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA query_only = ON")
        yield conn, conn.cursor()
    finally:
        conn.close()


def _table_exists(cursor: sqlite3.Cursor, table_name: str) -> bool:
    cursor.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    )
    return cursor.fetchone() is not None


def _table_columns(cursor: sqlite3.Cursor, table_name: str) -> set[str]:
    cursor.execute(f"PRAGMA table_info({table_name})")
    return {str(row[1]) for row in cursor.fetchall()}


def _read_settings_readonly(
    cursor: sqlite3.Cursor, canonical_id: int
) -> tuple[int, int, int | None, str | None]:
    """Return (season, month, max_month, nickname) without mutating the DB."""
    if not _table_exists(cursor, "settings"):
        return 1, 1, None, None
    cols = _table_columns(cursor, "settings")
    season_col = "current_season" if "current_season" in cols else "1"
    month_col = "current_month" if "current_month" in cols else "1"
    max_month_col = "max_month" if "max_month" in cols else "NULL"
    nick_col = "nickname" if "nickname" in cols else "NULL"
    cursor.execute(
        f"SELECT {season_col}, {month_col}, {max_month_col}, {nick_col} "
        "FROM settings WHERE guild_id=?",
        (canonical_id,),
    )
    row = cursor.fetchone()
    if not row:
        return 1, 1, None, None
    season = int(row[0]) if row[0] is not None else 1
    month = int(row[1]) if row[1] is not None else 1
    max_month = int(row[2]) if row[2] is not None else None
    nickname = str(row[3]).strip() if row[3] else None
    return season, month, max_month, nickname


def _read_leagues_readonly(
    cursor: sqlite3.Cursor,
) -> list[tuple[str, int | None, int | None, str, str, int | None, int]]:
    """Read league definitions from an open read-only cursor."""
    if not _table_exists(cursor, "leagues"):
        return []
    cols = _table_columns(cursor, "leagues")
    min_kind_expr = "COALESCE(min_kind,'n')" if "min_kind" in cols else "'n'"
    max_kind_expr = "COALESCE(max_kind,'n')" if "max_kind" in cols else "'n'"
    role_id_expr = "role_id" if "role_id" in cols else "NULL"
    disc_expr = "COALESCE(discovered, 0)" if "discovered" in cols else "0"
    cursor.execute(
        f"SELECT name, min_elo, max_elo, {min_kind_expr}, {max_kind_expr}, "
        f"{role_id_expr}, {disc_expr} FROM leagues"
    )
    rows = cursor.fetchall()
    rows.sort(key=_league_sort_key)
    return rows


def _read_private_log_channel_id_readonly() -> int | None:
    """Read PRIVATE_GUILD_ID's log channel without creating or migrating a DB."""
    db_path = find_physical_db_path(PRIVATE_GUILD_ID)
    if not db_path or not os.path.isfile(db_path):
        return None
    try:
        with _readonly_sqlite(db_path) as (_conn, cursor):
            if not _table_exists(cursor, "settings"):
                return None
            cols = _table_columns(cursor, "settings")
            if "log_channel_id" not in cols:
                return None
            cursor.execute(
                "SELECT log_channel_id FROM settings WHERE guild_id=?",
                (PRIVATE_GUILD_ID,),
            )
            row = cursor.fetchone()
            return int(row[0]) if row and row[0] is not None else None
    except sqlite3.Error:
        return None


def _chunk_plain_text(text: str, *, max_len: int = 1950) -> list[str]:
    """Split a plain-text message cleanly on line boundaries within Discord's 2000-char limit."""
    if not text:
        return []
    chunks: list[str] = []
    current = ""
    for line in text.splitlines():
        while len(line) > max_len:
            part = line[:max_len]
            line = line[max_len:]
            if current:
                chunks.append(current)
                current = ""
            chunks.append(part)
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > max_len:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def _build_preview_change_lines(
    changes: list[tuple[str, int, int, int]],
    player_info: dict[str, tuple[str, int]],
    leagues: list[tuple],
) -> tuple[list[str], int]:
    """Build preview lines using real player names, real numbers, and merged
    league transitions, e.g.:
        Senko 600->550 (-50, 15 games); Platinum -> Gold

    Returns (lines, league_change_count).
    """
    lines: list[str] = []
    league_change_count = 0
    for idx, (player_id_raw, old_elo, new_elo, games_played) in enumerate(
        changes, start=1
    ):
        pid = str(player_id_raw)
        info = player_info.get(pid)
        raw_name = info[0] if info is not None else pid
        total_games = int(info[1]) if info is not None else int(games_played)
        safe_name = discord.utils.escape_markdown(str(raw_name))

        delta = int(new_elo) - int(old_elo)
        delta_text = f"+{delta}" if delta >= 0 else str(delta)
        games_label = "game" if int(games_played) == 1 else "games"
        line = (
            f"{idx}. {safe_name} {int(old_elo)}->{int(new_elo)} "
            f"({delta_text}, {int(games_played)} {games_label})"
        )

        if leagues and total_games > 0:
            old_league = pick_league_name_for_elo(leagues, int(old_elo))
            new_league = pick_league_name_for_elo(leagues, int(new_elo))
            if (
                old_league is not None
                and new_league is not None
                and old_league.casefold() != new_league.casefold()
            ):
                league_change_count += 1
                line = f"{line}; {old_league} -> {new_league}"

        lines.append(line)
    return lines, league_change_count


def _build_preview_inactive_lines(
    inactive_players: list[tuple[str, str, int]],
) -> list[str]:
    """Build numbered preview lines for inactive players (0 games this month)."""
    return [
        f"{idx}. {discord.utils.escape_markdown(str(name))} {int(elo)} (unchanged - inactive, 0 games)"
        for idx, (_pid, name, elo) in enumerate(inactive_players, start=1)
    ]


def _format_file_size(path: str) -> str:
    try:
        size_bytes = os.path.getsize(path)
    except OSError:
        return "unknown"
    if size_bytes >= 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.2f} MB"
    if size_bytes >= 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes} B"


def _format_channel_label(
    channel: discord.abc.GuildChannel | None, channel_id: int | None
) -> str:
    if channel_id is None:
        return "none"
    name = getattr(channel, "name", None)
    if name:
        return f"#{name} ({channel_id})"
    return f"channel:{channel_id}"


async def _resolve_and_check_channel(
    bot: commands.Bot,
    guild_id: int,
    channel_id: int | None,
    *,
    role_label: str,
    source: str | None = None,
    require_embed_links: bool = True,
    require_attach_files: bool = False,
) -> _ChannelCheck:
    if channel_id is None:
        return _ChannelCheck(
            guild_id=guild_id,
            channel_id=None,
            role_label=role_label,
            source=source,
            channel=None,
            status="NOT CONFIGURED",
        )

    channel = bot.get_channel(channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(channel_id)
        except Exception as exc:
            return _ChannelCheck(
                guild_id=guild_id,
                channel_id=channel_id,
                role_label=role_label,
                source=source,
                channel=None,
                status=f"NOT FOUND ({type(exc).__name__})",
            )

    guild = getattr(channel, "guild", None)
    me = getattr(guild, "me", None) if guild is not None else None
    if me is not None and hasattr(channel, "permissions_for"):
        perms = channel.permissions_for(me)
        missing: list[str] = []
        if not getattr(perms, "view_channel", True):
            missing.append("view_channel")
        if not getattr(perms, "send_messages", True):
            missing.append("send_messages")
        if require_embed_links and not getattr(perms, "embed_links", True):
            missing.append("embed_links")
        if require_attach_files and not getattr(perms, "attach_files", True):
            missing.append("attach_files")
        if missing:
            return _ChannelCheck(
                guild_id=guild_id,
                channel_id=channel_id,
                role_label=role_label,
                source=source,
                channel=channel,
                status=f"MISSING PERMS: {', '.join(missing)}",
            )

    return _ChannelCheck(
        guild_id=guild_id,
        channel_id=channel_id,
        role_label=role_label,
        source=source,
        channel=channel,
        status="OK",
    )


def _count_match_history_rows(
    cursor: sqlite3.Cursor, season: int, month: int
) -> int:
    if not _table_exists(cursor, "match_history"):
        return 0
    cursor.execute(
        "SELECT COUNT(*) FROM match_history WHERE season=? AND month=?",
        (int(season), int(month)),
    )
    row = cursor.fetchone()
    return int(row[0]) if row and row[0] is not None else 0


def _reconstruct_last_month_changes(
    month_dir: str,
    db_players: dict[str, tuple[str, int, int]],
) -> tuple[
    list[tuple[str, int, int, int]],
    dict[str, tuple[str, int]],
    list[tuple[str, str, int]],
    str | None,
]:
    """Reconstruct decay changes from lb/<id>/Season <S>/Month <M>/ files.

    Returns (changes, player_info, inactive_players, warning_note) where
    inactive_players is a list of (player_id, name, elo) for players with
    0 games played that month.
    """
    data_path = os.path.join(month_dir, "data.txt")
    games_path = os.path.join(month_dir, "games.txt")
    wins_path = os.path.join(month_dir, "w.txt")
    losses_path = os.path.join(month_dir, "l.txt")

    if not os.path.isdir(month_dir):
        return [], {}, [], f"Snapshot folder not found: `{month_dir}/`."

    data_rows = read_leaderboard_rows(data_path)
    games_rows = read_leaderboard_rows(games_path)
    wins_rows = read_leaderboard_rows(wins_path)
    losses_rows = read_leaderboard_rows(losses_path)

    if not data_rows or not games_rows:
        return (
            [],
            {},
            [],
            f"Missing or empty `data.txt` / `games.txt` in `{month_dir}/`.",
        )

    elo_by_id: dict[str, tuple[str, int]] = {}
    skipped_without_id = 0
    for name, val, discord_id in data_rows:
        if discord_id is None:
            skipped_without_id += 1
            continue
        elo_by_id[str(discord_id)] = (name, int(val))

    games_by_id: dict[str, int] = {}
    for _name, val, discord_id in games_rows:
        if discord_id is not None:
            games_by_id[str(discord_id)] = int(val)

    wins_by_id: dict[str, int] = {}
    for _name, val, discord_id in wins_rows:
        if discord_id is not None:
            wins_by_id[str(discord_id)] = int(val)

    losses_by_id: dict[str, int] = {}
    for _name, val, discord_id in losses_rows:
        if discord_id is not None:
            losses_by_id[str(discord_id)] = int(val)

    changes: list[tuple[str, int, int, int]] = []
    player_info: dict[str, tuple[str, int]] = {}
    inactive_players: list[tuple[str, str, int]] = []
    for pid, (name, old_elo) in elo_by_id.items():
        games_played = games_by_id.get(pid, 0)
        if games_played <= 0:
            inactive_players.append((pid, name, old_elo))
            continue
        new_elo = calculate_decayed_elo(old_elo, games_played)
        changes.append((pid, old_elo, new_elo, games_played))

        if pid in wins_by_id or pid in losses_by_id:
            total_games = wins_by_id.get(pid, 0) + losses_by_id.get(pid, 0)
        elif pid in db_players:
            total_games = db_players[pid][2]
        else:
            total_games = games_played
        player_info[pid] = (name, total_games)

    warning = None
    if skipped_without_id:
        warning = (
            f"Skipped {skipped_without_id} archive row(s) without Discord IDs."
        )
    return changes, player_info, inactive_players, warning


class PrivateDecayPreviewCog(commands.Cog, name="PrivateDecayPreview"):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @commands.command(
        name="decay_preview",
        hidden=True,
        help="Read-only preview of monthly decay routing and messages (private server only).",
        usage="-decay_preview <server_id> [last]",
    )
    @commands.check(is_admin)
    async def decay_preview(
        self,
        ctx: commands.Context,
        server_id: int,
        mode: str = "next",
    ) -> None:
        if not is_private_allowed(ctx.guild):
            return

        mode_norm = mode.strip().lower()
        if mode_norm not in ("next", "last"):
            await ctx.send(
                embed=discord.Embed(
                    title="Invalid Mode",
                    description="Usage: `-decay_preview <server_id>` or `-decay_preview <server_id> last`.",
                    color=discord.Color.red(),
                ),
                allowed_mentions=_NO_MENTIONS,
            )
            return

        canonical_id = resolve_canonical_guild_id(server_id)
        db_path = find_physical_db_path(canonical_id)
        if not db_path or not os.path.isfile(db_path):
            await ctx.send(
                embed=discord.Embed(
                    title="Database Not Found",
                    description=(
                        f"No database file was found for server `{server_id}` "
                        f"(canonical Primary `{canonical_id}`)."
                    ),
                    color=discord.Color.red(),
                ),
                allowed_mentions=_NO_MENTIONS,
            )
            return

        group_ids = get_group_guild_ids(canonical_id)
        group_status_lines: list[str] = []
        active_guild_ids: list[int] = []
        for gid in group_ids:
            state = get_server_state(gid)
            is_active = (
                gid == PRIVATE_GUILD_ID
                or state is None
                or bool(state["is_active"])
            )
            role_tag = "Primary" if gid == canonical_id else "Secondary"
            state_tag = "active" if is_active else "shutdown"
            guild_obj = self.bot.get_guild(gid)
            gname = f" ({guild_obj.name})" if guild_obj is not None else ""
            group_status_lines.append(
                f"- `{gid}`{gname} [{role_tag}, {state_tag}]"
            )
            if is_active:
                active_guild_ids.append(gid)

        # Read all target DB data in strict read-only mode.
        with _readonly_sqlite(db_path) as (_conn, cursor):
            season, month, max_month, nickname = _read_settings_readonly(
                cursor, canonical_id
            )
            leagues = _read_leagues_readonly(cursor)

            db_players: dict[str, tuple[str, int, int]] = {}
            if _table_exists(cursor, "players"):
                cursor.execute(
                    "SELECT id, name, elo, games_won, games_lost FROM players"
                )
                for pid, pname, elo, gw, gl in cursor.fetchall():
                    db_players[str(pid)] = (
                        str(pname),
                        int(elo),
                        int(gw) + int(gl),
                    )

            changes: list[tuple[str, int, int, int]] = []
            player_info: dict[str, tuple[str, int]] = {}
            inactive_players: list[tuple[str, str, int]] = []
            primary_embed: discord.Embed | None = None
            secondary_embed: discord.Embed | None = None
            cont_embeds: list[discord.Embed] = []
            inactive_preview_embeds: list[discord.Embed] = []
            league_change_count = 0
            cross_check_lines: list[str] = []

            lb_root = get_lb_root(canonical_id)

            if mode_norm == "next":
                is_last_month = max_month is not None and month >= max_month
                new_season, new_month = (
                    (season + 1, 1) if is_last_month else (season, month + 1)
                )
                backup_season, backup_month = season, month
                month_dir = os.path.join(
                    lb_root, f"Season {season}", f"Month {month}"
                )
                month_log_line = (
                    f"Would export standings snapshot ({len(db_players)} player(s)) "
                    f"into `{month_dir}/`."
                )

                purge_target = two_months_before(
                    new_season, new_month, max_month
                )
                if purge_target is None:
                    purge_log_line = (
                        "History purge skipped: could not resolve a season/month "
                        "2 months back (check /months configuration)."
                    )
                else:
                    ts, tm = purge_target
                    purge_count = _count_match_history_rows(cursor, ts, tm)
                    if purge_count > 0:
                        purge_log_line = (
                            f"Would archive `S{ts}M{tm}_archive.xlsx` and purge "
                            f"{purge_count} match_history row(s) from Season {ts}, Month {tm}."
                        )
                    else:
                        purge_log_line = (
                            f"History purge skipped: no recorded matches in "
                            f"Season {ts}, Month {tm}."
                        )

                if is_last_month:
                    overall_dir = os.path.join(
                        lb_root, f"Season {season}", "Overall"
                    )
                    overall_log_line = (
                        f"Would aggregate Season {season} into `{overall_dir}/`."
                    )
                    c_reg_log_line = (
                        f"Would run `-c_reg` automatically for {len(db_players)} "
                        f"registered player(s)."
                    )
                    primary_embed = discord.Embed(
                        title="Season Complete - Elo Decay Skipped",
                        description=(
                            f"{season_end_notice(season, auto_clear_registrations=True)}\n\n"
                            f"**Season/Month transition:** Season {season}, Month {month} "
                            f"-> Season {new_season}, Month {new_month}\n\n"
                            f"**File export log:**\n- {month_log_line}\n"
                            f"- {overall_log_line}\n- {purge_log_line}\n- {c_reg_log_line}"
                        ),
                        color=discord.Color.blue(),
                    )
                    secondary_embed = discord.Embed(
                        title="Season Complete - Elo Decay Skipped",
                        description=(
                            f"{season_end_notice(season, auto_clear_registrations=True)}\n\n"
                            f"**Season/Month transition:** Season {season}, Month {month} "
                            f"-> Season {new_season}, Month {new_month}"
                        ),
                        color=discord.Color.blue(),
                    )
                else:
                    if _table_exists(cursor, "players"):
                        changes = apply_elo_decay_in_transaction(
                            cursor, apply=False
                        )
                        cursor.execute(
                            "SELECT id, name, elo FROM players WHERE games_played_this_month = 0"
                        )
                        inactive_players = [
                            (str(pid), str(pname), int(elo))
                            for pid, pname, elo in cursor.fetchall()
                        ]
                    player_info = {
                        pid: (info[0], info[2])
                        for pid, info in db_players.items()
                    }
                    summary_lines, league_change_count = _build_preview_change_lines(
                        changes, player_info, leagues
                    )
                    summary_chunks = chunk_decay_summary(summary_lines)
                    primary_embed = discord.Embed(
                        title="Elo Decay Applied (automatic)",
                        description=(
                            "Elo decay has been applied automatically, and monthly stats "
                            "have been reset.\n\n"
                            f"**Season/Month transition:** Season {season}, Month {month} "
                            f"-> Season {new_season}, Month {new_month}\n"
                            f"**Stats:** {len(changes)} decayed player(s), "
                            f"{league_change_count} league change(s)\n\n"
                            f"**File export log:**\n- {month_log_line}\n- {purge_log_line}\n\n"
                            f"{summary_chunks[0]}"
                        ),
                        color=discord.Color.green(),
                    )
                    secondary_embed = discord.Embed(
                        title="Elo Decay Applied (automatic)",
                        description=(
                            "Elo decay has been applied automatically, and monthly stats "
                            "have been reset.\n\n"
                            f"**Season/Month transition:** Season {season}, Month {month} "
                            f"-> Season {new_season}, Month {new_month}\n"
                            f"**Stats:** {len(changes)} decayed player(s), "
                            f"{league_change_count} league change(s)\n\n"
                            f"{summary_chunks[0]}"
                        ),
                        color=discord.Color.green(),
                    )
                    for chunk in summary_chunks[1:]:
                        cont_embeds.append(
                            discord.Embed(
                                title="Elo Decay Applied (automatic, cont.)",
                                description=chunk,
                                color=discord.Color.green(),
                            )
                        )
                    if inactive_players:
                        inactive_lines = _build_preview_inactive_lines(inactive_players)
                        for idx, ichunk in enumerate(chunk_decay_summary(inactive_lines, max_len=3500)):
                            inactive_preview_embeds.append(
                                discord.Embed(
                                    title="Unchanged Players (Inactive)"
                                    if idx == 0
                                    else "Unchanged Players (Inactive, cont.)",
                                    description=(
                                        f"The following {len(inactive_players)} "
                                        f"{'player' if len(inactive_players) == 1 else 'players'} "
                                        f"had 0 games played this month, so their Elo remained unchanged:\n\n{ichunk}"
                                        if idx == 0
                                        else ichunk
                                    ),
                                    color=discord.Color.light_grey(),
                                )
                            )
            else:
                prev = _step_back_one_month(season, month, max_month)
                if prev is None:
                    await ctx.send(
                        embed=discord.Embed(
                            title="Cannot Resolve Previous Month",
                            description=(
                                f"Current cursor is Season {season}, Month {month} "
                                f"(max_month={max_month}). Could not step back one month."
                            ),
                            color=discord.Color.red(),
                        ),
                        allowed_mentions=_NO_MENTIONS,
                    )
                    return

                prev_season, prev_month = prev
                backup_season, backup_month = prev_season, prev_month
                month_dir = os.path.join(
                    lb_root, f"Season {prev_season}", f"Month {prev_month}"
                )
                overall_dir = os.path.join(
                    lb_root, f"Season {prev_season}", "Overall"
                )
                was_last_month = (
                    max_month is not None and prev_month >= max_month
                ) or os.path.isdir(overall_dir)

                current_month_matches = _count_match_history_rows(
                    cursor, season, month
                )
                cross_check_lines.append(
                    f"- Current DB cursor: Season {season}, Month {month} "
                    f"({current_month_matches} match_history row(s) recorded in current month)."
                )

                if was_last_month:
                    month_exists = os.path.isdir(month_dir)
                    overall_exists = os.path.isdir(overall_dir)
                    cross_check_lines.append(
                        f"- Detected final month of Season {prev_season} "
                        f"(Month folder exists: {month_exists}, Overall folder exists: {overall_exists})."
                    )
                    primary_embed = discord.Embed(
                        title="Season Complete - Elo Decay Skipped",
                        description=(
                            f"{season_end_notice(prev_season, auto_clear_registrations=True)}\n\n"
                            f"**Season/Month transition:** Season {prev_season}, Month {prev_month} "
                            f"-> Season {season}, Month {month}\n\n"
                            f"**File export log:**\n"
                            f"- Snapshot folder `{month_dir}/` (exists: {month_exists})\n"
                            f"- Overall folder `{overall_dir}/` (exists: {overall_exists})"
                        ),
                        color=discord.Color.blue(),
                    )
                    secondary_embed = discord.Embed(
                        title="Season Complete - Elo Decay Skipped",
                        description=(
                            f"{season_end_notice(prev_season, auto_clear_registrations=True)}\n\n"
                            f"**Season/Month transition:** Season {prev_season}, Month {prev_month} "
                            f"-> Season {season}, Month {month}"
                        ),
                        color=discord.Color.blue(),
                    )
                else:
                    changes, player_info, inactive_players, warning = (
                        _reconstruct_last_month_changes(month_dir, db_players)
                    )
                    if warning:
                        cross_check_lines.append(f"- Warning: {warning}")

                    matched = 0
                    mismatches: list[str] = []
                    missing_in_db = 0
                    for pid, _old_elo, expected_new_elo, _games in changes:
                        db_row = db_players.get(pid)
                        if db_row is None:
                            missing_in_db += 1
                            continue
                        if db_row[1] == expected_new_elo:
                            matched += 1
                        else:
                            mismatches.append(
                                f"{db_row[0]} (`{pid}`): expected {expected_new_elo}, DB {db_row[1]}"
                            )
                    cross_check_lines.append(
                        f"- Cross-check against current DB players: {matched}/{len(changes)} "
                        f"exact match, {len(mismatches)} differing, {missing_in_db} not in DB."
                    )
                    if mismatches:
                        sample = "; ".join(mismatches[:5])
                        extra = (
                            f" (+{len(mismatches) - 5} more)"
                            if len(mismatches) > 5
                            else ""
                        )
                        cross_check_lines.append(
                            f"- Sample Elo diffs (expected if new matches were played): {sample}{extra}"
                        )

                    summary_lines, league_change_count = _build_preview_change_lines(
                        changes, player_info, leagues
                    )
                    summary_chunks = chunk_decay_summary(summary_lines)
                    primary_embed = discord.Embed(
                        title="Elo Decay Applied (automatic)",
                        description=(
                            "Elo decay has been applied automatically, and monthly stats "
                            "have been reset.\n\n"
                            f"**Season/Month transition:** Season {prev_season}, Month {prev_month} "
                            f"-> Season {season}, Month {month}\n"
                            f"**Stats:** {len(changes)} decayed player(s), "
                            f"{league_change_count} league change(s)\n\n"
                            f"**File export log:**\n- Reconstructed from `{month_dir}/`\n\n"
                            f"{summary_chunks[0]}"
                        ),
                        color=discord.Color.green(),
                    )
                    secondary_embed = discord.Embed(
                        title="Elo Decay Applied (automatic)",
                        description=(
                            "Elo decay has been applied automatically, and monthly stats "
                            "have been reset.\n\n"
                            f"**Season/Month transition:** Season {prev_season}, Month {prev_month} "
                            f"-> Season {season}, Month {month}\n"
                            f"**Stats:** {len(changes)} decayed player(s), "
                            f"{league_change_count} league change(s)\n\n"
                            f"{summary_chunks[0]}"
                        ),
                        color=discord.Color.green(),
                    )
                    for chunk in summary_chunks[1:]:
                        cont_embeds.append(
                            discord.Embed(
                                title="Elo Decay Applied (automatic, cont.)",
                                description=chunk,
                                color=discord.Color.green(),
                            )
                        )
                    if inactive_players:
                        inactive_lines = _build_preview_inactive_lines(inactive_players)
                        for idx, ichunk in enumerate(chunk_decay_summary(inactive_lines, max_len=3500)):
                            inactive_preview_embeds.append(
                                discord.Embed(
                                    title="Unchanged Players (Inactive)"
                                    if idx == 0
                                    else "Unchanged Players (Inactive, cont.)",
                                    description=(
                                        f"The following {len(inactive_players)} "
                                        f"{'player' if len(inactive_players) == 1 else 'players'} "
                                        f"had 0 games played this month, so their Elo remained unchanged:\n\n{ichunk}"
                                        if idx == 0
                                        else ichunk
                                    ),
                                    color=discord.Color.light_grey(),
                                )
                            )

        # Routing & permission checks across all active servers in the group.
        primary_decay_check: _ChannelCheck | None = None
        secondary_decay_checks: list[_ChannelCheck] = []
        seen_decay_cids: set[int] = set()
        for gid in active_guild_ids:
            is_primary = gid == canonical_id
            cid, source = get_local_decay_log_channel_info(gid)
            if cid is not None and cid in seen_decay_cids:
                continue
            if cid is not None:
                seen_decay_cids.add(cid)
            check = await _resolve_and_check_channel(
                self.bot,
                gid,
                cid,
                role_label="Primary -decay_setup"
                if is_primary
                else "Secondary -decay_setup",
                source=source,
                require_embed_links=True,
                require_attach_files=False,
            )
            if is_primary:
                primary_decay_check = check
            else:
                secondary_decay_checks.append(check)

        backup_cid = _read_private_log_channel_id_readonly()
        backup_check = await _resolve_and_check_channel(
            self.bot,
            PRIVATE_GUILD_ID,
            backup_cid,
            role_label="Private -log backup",
            require_embed_links=False,
            require_attach_files=True,
        )
        backup_name = f"{nickname or canonical_id}_S{backup_season}M{backup_month}.db"
        backup_size = _format_file_size(db_path)

        # Build routing & permission report embed.
        decay_route_lines: list[str] = []
        if primary_decay_check is not None:
            src_text = primary_decay_check.source or "none"
            decay_route_lines.append(
                f"- Primary `{primary_decay_check.guild_id}`: "
                f"{_format_channel_label(primary_decay_check.channel, primary_decay_check.channel_id)} "
                f"[source: {src_text}] - {primary_decay_check.status}"
            )
        else:
            decay_route_lines.append(
                f"- Primary `{canonical_id}`: skipped (server is shutdown)"
            )
        for chk in secondary_decay_checks:
            src_text = chk.source or "none"
            decay_route_lines.append(
                f"- Secondary `{chk.guild_id}`: "
                f"{_format_channel_label(chk.channel, chk.channel_id)} "
                f"[source: {src_text}] - {chk.status}"
            )

        backup_line = (
            f"- {_format_channel_label(backup_check.channel, backup_check.channel_id)} "
            f"- {backup_check.status}\n"
            f"- File: `{backup_name}` (`{db_path}`, {backup_size})"
        )

        report_embed = discord.Embed(
            title=f"Decay Preview Report ({mode_norm})",
            description=(
                f"**Input server:** `{server_id}` -> **Canonical Primary:** `{canonical_id}`\n"
                f"**Database:** `{db_path}` ({backup_size})\n"
                f"**Summary:** {len(db_players)} registered player(s) | "
                f"{len(changes)} decayed | {league_change_count} league change(s)\n\n"
                f"**Group servers:**\n" + "\n".join(group_status_lines)
            ),
            color=discord.Color.blurple(),
        )
        report_embed.add_field(
            name="Decay Log Channels (-decay_setup)",
            value="\n".join(decay_route_lines)[:1024],
            inline=False,
        )
        report_embed.add_field(
            name="DB Backup & Decay Files (-log on private server)",
            value=backup_line[:1024],
            inline=False,
        )
        if cross_check_lines:
            report_embed.add_field(
                name="Snapshot Cross-Check",
                value="\n".join(cross_check_lines)[:1024],
                inline=False,
            )

        await ctx.send(embed=report_embed, allowed_mentions=_NO_MENTIONS)

        # Preview actual messages grouped by target audience.
        if primary_embed is not None:
            if primary_decay_check and primary_decay_check.channel_id is not None:
                primary_label = _format_channel_label(
                    primary_decay_check.channel, primary_decay_check.channel_id
                )
            else:
                primary_label = "no Primary channel configured/active"
            await ctx.send(
                content=f"[Preview -> Primary {primary_label}]",
                embed=primary_embed,
                allowed_mentions=_NO_MENTIONS,
            )

        configured_secondaries = [
            chk for chk in secondary_decay_checks if chk.channel_id is not None
        ]
        if secondary_embed is not None and configured_secondaries:
            sec_labels = ", ".join(
                _format_channel_label(chk.channel, chk.channel_id)
                for chk in configured_secondaries
            )
            await ctx.send(
                content=f"[Preview -> Secondary: {sec_labels}]",
                embed=secondary_embed,
                allowed_mentions=_NO_MENTIONS,
            )

        if cont_embeds or inactive_preview_embeds:
            all_decay_labels = []
            if primary_decay_check and primary_decay_check.channel_id is not None:
                all_decay_labels.append(
                    _format_channel_label(
                        primary_decay_check.channel,
                        primary_decay_check.channel_id,
                    )
                )
            for chk in configured_secondaries:
                all_decay_labels.append(
                    _format_channel_label(chk.channel, chk.channel_id)
                )
            cont_target_text = (
                ", ".join(all_decay_labels)
                if all_decay_labels
                else "no configured decay log channel"
            )
            for idx, cont_embed in enumerate(cont_embeds, start=1):
                await ctx.send(
                    content=f"[Preview -> Primary & Secondary (cont. {idx}/{len(cont_embeds)}): {cont_target_text}]",
                    embed=cont_embed,
                    allowed_mentions=_NO_MENTIONS,
                )
            for idx, inactive_embed in enumerate(inactive_preview_embeds, start=1):
                await ctx.send(
                    content=f"[Preview -> Primary & Secondary (inactive {idx}/{len(inactive_preview_embeds)}): {cont_target_text}]",
                    embed=inactive_embed,
                    allowed_mentions=_NO_MENTIONS,
                )

    @commands.command(
        name="decay_resend",
        hidden=True,
        help="Reconstruct and resend the last monthly decay log without modifying any DB/Elo data (private server only).",
        usage="-decay_resend <server_id>",
    )
    @commands.check(is_admin)
    async def decay_resend(
        self,
        ctx: commands.Context,
        server_id: int,
    ) -> None:
        if not is_private_allowed(ctx.guild):
            return

        canonical_id = resolve_canonical_guild_id(server_id)
        db_path = find_physical_db_path(canonical_id)
        if not db_path or not os.path.isfile(db_path):
            await ctx.send(
                embed=discord.Embed(
                    title="Database Not Found",
                    description=(
                        f"No database file was found for server `{server_id}` "
                        f"(canonical Primary `{canonical_id}`)."
                    ),
                    color=discord.Color.red(),
                ),
                allowed_mentions=_NO_MENTIONS,
            )
            return

        targets = get_group_decay_log_targets(canonical_id)
        if not targets:
            await ctx.send(
                embed=discord.Embed(
                    title="No Decay Log Channels Configured",
                    description=(
                        f"No active `-decay_setup` channels were found for server "
                        f"`{server_id}` (canonical Primary `{canonical_id}`)."
                    ),
                    color=discord.Color.red(),
                ),
                allowed_mentions=_NO_MENTIONS,
            )
            return

        with _readonly_sqlite(db_path) as (_conn, cursor):
            season, month, max_month, nickname = _read_settings_readonly(
                cursor, canonical_id
            )
            leagues = _read_leagues_readonly(cursor)
            db_players: dict[str, tuple[str, int, int]] = {}
            if _table_exists(cursor, "players"):
                cursor.execute(
                    "SELECT id, name, elo, games_won, games_lost FROM players"
                )
                for pid, pname, elo, gw, gl in cursor.fetchall():
                    db_players[str(pid)] = (
                        str(pname),
                        int(elo),
                        int(gw) + int(gl),
                    )

        prev = _step_back_one_month(season, month, max_month)
        if prev is None:
            await ctx.send(
                embed=discord.Embed(
                    title="Cannot Resolve Previous Month",
                    description=(
                        f"Current cursor is Season {season}, Month {month} "
                        f"(max_month={max_month}). Could not step back one month."
                    ),
                    color=discord.Color.red(),
                ),
                allowed_mentions=_NO_MENTIONS,
            )
            return

        prev_season, prev_month = prev
        lb_root = get_lb_root(canonical_id)
        month_dir = os.path.join(
            lb_root, f"Season {prev_season}", f"Month {prev_month}"
        )
        overall_dir = os.path.join(lb_root, f"Season {prev_season}", "Overall")
        was_last_month = (
            max_month is not None and prev_month >= max_month
        ) or os.path.isdir(overall_dir)

        transition_label = (
            f"Season {prev_season}, Month {prev_month} -> Season {season}, Month {month}"
        )
        cont_embeds: list[discord.Embed] = []
        inactive_embeds: list[discord.Embed] = []
        inactive_preview_text: str | None = None
        affected_count = 0
        inactive_count = 0

        if was_last_month:
            primary_embed = discord.Embed(
                title="Season Complete - Elo Decay Skipped",
                description=(
                    f"{season_end_notice(prev_season, auto_clear_registrations=True)}\n\n"
                    f"**Season/Month transition:** {transition_label}\n\n"
                    f"**File export log:**\n- Exported `{month_dir}/` and `{overall_dir}/`"
                ),
                color=discord.Color.blue(),
            )
            secondary_embed = discord.Embed(
                title="Season Complete - Elo Decay Skipped",
                description=(
                    f"{season_end_notice(prev_season, auto_clear_registrations=True)}\n\n"
                    f"**Season/Month transition:** {transition_label}"
                ),
                color=discord.Color.blue(),
            )
            preview_text = (
                "**Content to be sent:**\n"
                "**Season Complete - Elo Decay Skipped**\n"
                f"{season_end_notice(prev_season, auto_clear_registrations=True)}\n\n"
                f"**Season/Month transition:** {transition_label}\n\n"
                f"**File export log (Primary only):**\n- Exported `{month_dir}/` and `{overall_dir}/`"
            )
        else:
            changes, player_info, inactive_players, warning = (
                _reconstruct_last_month_changes(month_dir, db_players)
            )
            if not changes and not inactive_players and warning:
                await ctx.send(
                    embed=discord.Embed(
                        title="Snapshot Not Available",
                        description=warning,
                        color=discord.Color.red(),
                    ),
                    allowed_mentions=_NO_MENTIONS,
                )
                return

            affected_count = len(changes)
            inactive_count = len(inactive_players)
            summary_lines = build_decay_summary_lines(
                changes, player_info=player_info, leagues=leagues
            )
            summary_chunks = chunk_decay_summary(summary_lines, max_len=3400)
            primary_embed = discord.Embed(
                title="Elo Decay Applied (automatic)",
                description=(
                    "Elo decay has been applied automatically, and monthly stats "
                    "have been reset.\n\n"
                    f"**Season/Month transition:** {transition_label}\n\n"
                    f"**File export log:**\n- Archived standings in `{month_dir}/`\n\n"
                    f"{summary_chunks[0]}"
                ),
                color=discord.Color.green(),
            )
            secondary_embed = discord.Embed(
                title="Elo Decay Applied (automatic)",
                description=(
                    "Elo decay has been applied automatically, and monthly stats "
                    "have been reset.\n\n"
                    f"**Season/Month transition:** {transition_label}\n\n"
                    f"{summary_chunks[0]}"
                ),
                color=discord.Color.green(),
            )
            for chunk in summary_chunks[1:]:
                cont_embeds.append(
                    discord.Embed(
                        title="Elo Decay Applied (automatic, cont.)",
                        description=chunk,
                        color=discord.Color.green(),
                    )
                )
            inactive_embeds = build_inactive_decay_embeds(
                [(pid, elo) for pid, _name, elo in inactive_players]
            )

            preview_lines, _league_count = _build_preview_change_lines(
                changes, player_info, leagues
            )
            changes_block = (
                "\n".join(preview_lines)
                if preview_lines
                else "No player had games played this month, so no Elo was decayed."
            )
            preview_text = (
                "**Content to be sent:**\n"
                "**Elo Decay Applied (automatic)**\n"
                "Elo decay has been applied automatically, and monthly stats "
                "have been reset.\n\n"
                f"**Season/Month transition:** {transition_label}\n\n"
                f"**File export log (Primary only):**\n- Archived standings in `{month_dir}/`\n\n"
                f"**Elo & League changes ({affected_count} "
                f"{'player' if affected_count == 1 else 'players'}):**\n"
                f"{changes_block}"
            )
            if inactive_players:
                inactive_preview_lines = _build_preview_inactive_lines(inactive_players)
                inactive_preview_text = (
                    f"**Unchanged Players (Inactive - 0 games this month, {inactive_count} "
                    f"{'player' if inactive_count == 1 else 'players'}):**\n"
                    + "\n".join(inactive_preview_lines)
                )

        target_lines: list[str] = []
        channel_labels: list[str] = []
        for target_gid, cid, is_primary in targets:
            ch = self.bot.get_channel(cid)
            ch_label = _format_channel_label(ch, cid)
            channel_labels.append(ch_label)
            role_tag = "Primary" if is_primary else "Secondary"
            target_guild = self.bot.get_guild(target_gid)
            gname = (
                nickname
                if (is_primary and nickname)
                else (target_guild.name if target_guild is not None else str(target_gid))
            )
            target_lines.append(
                f"- {role_tag} **{gname}** (`{target_gid}`): {ch_label}"
            )
        target_summary = "\n".join(target_lines)

        primary_guild = self.bot.get_guild(canonical_id)
        display_nickname = (
            nickname
            or (primary_guild.name if primary_guild is not None else str(canonical_id))
        )
        total_embeds = 1 + len(cont_embeds) + len(inactive_embeds)
        if was_last_month:
            payload_desc = (
                f"the Season {prev_season} completion notice "
                f"({total_embeds} {'embed' if total_embeds == 1 else 'embeds'})"
            )
        else:
            inactive_part = (
                f", {inactive_count} inactive"
                if inactive_count > 0
                else ""
            )
            payload_desc = (
                f"the Season {prev_season}, Month {prev_month} decay log "
                f"({affected_count} decayed{inactive_part}, "
                f"{total_embeds} {'embed' if total_embeds == 1 else 'embeds'})"
            )
        channels_text = ", ".join(channel_labels)

        # Send detailed content preview as plain text messages (auto-chunked
        # within Discord's 2000-char limit) instead of embeds. Inactive players
        # are sent in a separate message right after the last changed player.
        for chunk in _chunk_plain_text(preview_text, max_len=1950):
            await ctx.send(content=chunk, allowed_mentions=_NO_MENTIONS)
        if inactive_preview_text:
            for chunk in _chunk_plain_text(inactive_preview_text, max_len=1950):
                await ctx.send(content=chunk, allowed_mentions=_NO_MENTIONS)

        confirm_text = (
            f"I will send **{payload_desc}** to **{channels_text}** "
            f"of server **{display_nickname}** (`{canonical_id}`).\n"
            f"Please react with {YES_EMOJI} to confirm or {NO_EMOJI} to cancel "
            "within 5 minutes.\n\n"
            f"**Target `-decay_setup` channels:**\n{target_summary}\n\n"
            "This action is strictly read-only on the database and will NOT "
            "modify Elo or stats."
        )
        confirm_chunks = _chunk_plain_text(confirm_text, max_len=1950)
        for extra_confirm in confirm_chunks[:-1]:
            await ctx.send(content=extra_confirm, allowed_mentions=_NO_MENTIONS)
        message = await ctx.send(
            content=confirm_chunks[-1],
            allowed_mentions=_NO_MENTIONS,
        )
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
                await post_decay_log(
                    self.bot,
                    canonical_id,
                    primary_embed,
                    secondary_embed=secondary_embed,
                )
                for cont_embed in cont_embeds:
                    await post_decay_log(self.bot, canonical_id, cont_embed)
                for inactive_embed in inactive_embeds:
                    await post_decay_log(self.bot, canonical_id, inactive_embed)

                await message.edit(
                    content=(
                        f"**Decay Log Resent**\n"
                        f"Sent {total_embeds} decay log embed(s) for "
                        f"**{transition_label}** to **{channels_text}** "
                        f"of server **{display_nickname}** (`{canonical_id}`). "
                        "No database or Elo data was modified."
                    ),
                    allowed_mentions=_NO_MENTIONS,
                )
                await bot_log(
                    self.bot,
                    canonical_id,
                    "Command used: -decay_resend",
                    level="WARNING",
                    fields={
                        "User": f"{ctx.author.mention} ({ctx.author.id})",
                        "Transition": transition_label,
                        "Embeds sent": str(total_embeds),
                    },
                )
            else:
                await message.edit(
                    content="**Decay Resend Canceled**\nNo messages were sent.",
                    allowed_mentions=_NO_MENTIONS,
                )
        except asyncio.TimeoutError:
            await message.edit(
                content=(
                    "**Decay Resend Timed Out**\n"
                    "Confirmation timed out after 5 minutes. No messages were sent."
                ),
                allowed_mentions=_NO_MENTIONS,
            )

    @decay_resend.error
    async def decay_resend_error(
        self, ctx: commands.Context, error: commands.CommandError
    ) -> None:
        if isinstance(error, commands.CheckFailure):
            return
        if not is_private_allowed(ctx.guild):
            return
        if isinstance(error, commands.MissingRequiredArgument):
            await ctx.send(
                embed=discord.Embed(
                    title="Missing Argument",
                    description="Usage: `-decay_resend <server_id>`.",
                    color=discord.Color.red(),
                ),
                allowed_mentions=_NO_MENTIONS,
            )
        elif isinstance(error, commands.BadArgument):
            await ctx.send(
                embed=discord.Embed(
                    title="Bad Argument",
                    description="Server ID must be a valid integer.",
                    color=discord.Color.red(),
                ),
                allowed_mentions=_NO_MENTIONS,
            )

    @decay_preview.error
    async def decay_preview_error(
        self, ctx: commands.Context, error: commands.CommandError
    ) -> None:
        if isinstance(error, commands.CheckFailure):
            return
        if not is_private_allowed(ctx.guild):
            return
        if isinstance(error, commands.MissingRequiredArgument):
            await ctx.send(
                embed=discord.Embed(
                    title="Missing Argument",
                    description="Usage: `-decay_preview <server_id>` or `-decay_preview <server_id> last`.",
                    color=discord.Color.red(),
                ),
                allowed_mentions=_NO_MENTIONS,
            )
        elif isinstance(error, commands.BadArgument):
            await ctx.send(
                embed=discord.Embed(
                    title="Bad Argument",
                    description="Server ID must be a valid integer.",
                    color=discord.Color.red(),
                ),
                allowed_mentions=_NO_MENTIONS,
            )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(PrivateDecayPreviewCog(bot))
