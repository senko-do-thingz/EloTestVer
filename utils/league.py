import asyncio
import json
import logging

import discord

from db.elo_db import db_connection, db_exists
from db.server_control_db import (
    add_local_announce_channel_id,
    clear_pending_primary_strip_roles,
    clear_server_league_roles,
    delete_server_league_role,
    get_group_guild_ids,
    get_linked_guild_ids,
    get_local_announce_channel_ids,
    get_meta,
    get_pending_primary_strip_roles,
    get_server_league_role_id,
    get_server_league_roles,
    is_linked_secondary,
    is_server_active,
    remove_local_announce_channel_id,
    remove_pending_primary_strip_roles,
    resolve_canonical_guild_id,
    set_local_announce_channel_ids,
    set_meta,
    upsert_server_league_role,
)

logger = logging.getLogger(__name__)

# Shared per-secondary-guild registry for background provisioning and /start
# reconciliation tasks so leave/kick/disband/remove can always cancel them.
_secondary_sync_tasks: dict[int, asyncio.Task] = {}

# Per-guild asyncio.Lock registry to serialize provisioning, reconciliation,
# propagation, and cleanup so leave -> quick re-join can never race and wipe
# newly provisioned server_league_roles rows.
_guild_sync_locks: dict[int, asyncio.Lock] = {}


def _get_guild_sync_lock(guild_id: int) -> asyncio.Lock:
    gid = int(guild_id)
    lock = _guild_sync_locks.get(gid)
    if lock is None:
        lock = asyncio.Lock()
        _guild_sync_locks[gid] = lock
    return lock


async def _retry_discord_op(op, *, max_retries: int = 3):
    """Run an async Discord API operation with retry on HTTP 429 rate limits."""
    for attempt in range(max_retries):
        try:
            return await op()
        except discord.HTTPException as exc:
            if getattr(exc, "status", None) == 429 and attempt < max_retries - 1:
                retry_after = float(getattr(exc, "retry_after", 1.5) or 1.5)
                await asyncio.sleep(retry_after + 0.25)
                continue
            raise


def register_secondary_sync_task(secondary_guild_id: int, coro) -> asyncio.Task:
    """Cancel and await any in-flight sync task for guild before running *coro*."""
    sid = int(secondary_guild_id)
    prev = _secondary_sync_tasks.get(sid)

    async def _chained() -> None:
        if prev is not None and not prev.done():
            prev.cancel()
            try:
                await prev
            except asyncio.CancelledError:
                cur = asyncio.current_task()
                if cur is not None and cur.cancelling():
                    coro.close()
                    raise
            except Exception:
                pass
        await coro

    task = asyncio.create_task(_chained())
    _secondary_sync_tasks[sid] = task

    def _done(_t: asyncio.Task) -> None:
        if _secondary_sync_tasks.get(sid) is _t:
            _secondary_sync_tasks.pop(sid, None)
        if getattr(coro, "cr_frame", None) is not None:
            coro.close()

    task.add_done_callback(_done)
    return task


async def cancel_secondary_sync_task(secondary_guild_id: int) -> None:
    """Cancel and await any active provisioning/reconcile task for secondary_guild_id."""
    task = _secondary_sync_tasks.pop(int(secondary_guild_id), None)
    if task is None or task.done():
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception:
        pass


def cancel_all_secondary_sync_tasks() -> None:
    """Cancel every tracked provisioning/reconcile task (used on cog unload)."""
    for task in list(_secondary_sync_tasks.values()):
        if not task.done():
            task.cancel()
    _secondary_sync_tasks.clear()


# ---------------------------------------------------------------------------
# League data helpers
# ---------------------------------------------------------------------------

def _league_sort_key(row: tuple[str, int | None, int | None, str, str, int | None, int]):
    name, min_elo, max_elo, min_kind, max_kind, _role_id, _discovered = row
    eff_min = -10**18 if min_kind == "l" else (min_elo if min_elo is not None else -10**18)
    eff_max = 10**18 if max_kind == "h" else (max_elo if max_elo is not None else 10**18)
    return (eff_min, eff_max, name.lower())


def get_leagues(
    guild_id: int,
) -> list[tuple[str, int | None, int | None, str, str, int | None, int]]:
    with db_connection(guild_id) as (conn, cursor):
        cursor.execute(
            "SELECT name, min_elo, max_elo, COALESCE(min_kind,'n'), COALESCE(max_kind,'n'), role_id, COALESCE(discovered, 0) FROM leagues"
        )
        rows = cursor.fetchall()
    rows.sort(key=_league_sort_key)
    return rows


def get_leagues_for_guild(
    guild_id: int,
) -> list[tuple[str, int | None, int | None, str, str, int | None, int]]:
    """Return leagues with role_id resolved for the physical *guild_id*.

    For standalone/primary servers this is identical to `get_leagues(guild_id)`.
    For a linked secondary server, each league's role_id is replaced with its
    mapped role ID from `server_league_roles` (or None if not yet provisioned),
    so secondary servers never render Primary's role IDs (`@deleted-role`).
    """
    gid = int(guild_id)
    leagues = get_leagues(gid)
    if not is_linked_secondary(gid):
        return leagues

    mapped = {
        row["league_name"].casefold(): row["role_id"]
        for row in get_server_league_roles(gid)
    }
    return [
        (name, min_elo, max_elo, min_kind, max_kind, mapped.get(name.casefold()), discovered)
        for (name, min_elo, max_elo, min_kind, max_kind, _primary_rid, discovered) in leagues
    ]


def set_leagues(
    guild_id: int,
    leagues: list[tuple[str, int | None, int | None, str, str, int | None, int]],
) -> None:
    with db_connection(guild_id) as (conn, cursor):
        cursor.execute("DELETE FROM leagues")
        cursor.executemany(
            "INSERT INTO leagues (name, min_elo, max_elo, min_kind, max_kind, role_id, discovered) VALUES (?, ?, ?, ?, ?, ?, ?)",
            leagues,
        )
        conn.commit()


def pick_league_name_for_elo(
    leagues: list[tuple], elo: int
) -> str | None:
    """Return the matching league name for *elo* purely from Elo bounds (role-ID independent)."""
    for row in leagues:
        name, min_elo, max_elo, min_kind, max_kind = row[0], row[1], row[2], row[3], row[4]
        if min_kind == "l":
            if max_elo is not None and elo <= max_elo:
                return name
            continue
        if max_kind == "h":
            if min_elo is not None and elo >= min_elo:
                return name
            continue
        if min_elo is None or max_elo is None:
            continue
        if min_elo <= elo <= max_elo:
            return name
    return None


def pick_league_role_id_for_elo(
    leagues: list[tuple[str, int | None, int | None, str, str, int | None]], elo: int
) -> int | None:
    for _name, min_elo, max_elo, min_kind, max_kind, role_id in leagues:
        if role_id is None:
            continue
        if min_kind == "l":
            if max_elo is not None and elo <= max_elo:
                return role_id
            continue
        if max_kind == "h":
            if min_elo is not None and elo >= min_elo:
                return role_id
            continue
        if min_elo is None or max_elo is None:
            continue
        if min_elo <= elo <= max_elo:
            return role_id
    return None


def format_league_stat_line(
    leagues: list[tuple[str, int | None, int | None, str, str, int | None, int]],
    elo: int,
    games_won: int,
    games_lost: int,
    cursor,
    *,
    guild_id: int | None = None,
) -> str:
    first_place = "\N{FIRST PLACE MEDAL}"
    if int(games_won) + int(games_lost) <= 0:
        return f"{first_place} League: -"

    if guild_id is not None and is_linked_secondary(guild_id):
        resolved_leagues = [
            (n, mi, ma, mik, mak, get_server_league_role_id(guild_id, n), d)
            for (n, mi, ma, mik, mak, _rid, d) in leagues
        ]
    else:
        resolved_leagues = leagues

    league_name = pick_league_name_for_elo(resolved_leagues, int(elo))
    if league_name is None:
        return f"{first_place} League: -"

    matched_role_id = next(
        (rid for (n, _mi, _ma, _mik, _mak, rid, _d) in resolved_leagues if n.casefold() == league_name.casefold()),
        None,
    )
    # Standalone/Primary leagues without a role_id keep previous behavior ("-")
    if guild_id is None or not is_linked_secondary(guild_id):
        if matched_role_id is None:
            return f"{first_place} League: -"

    cursor.execute("SELECT id, elo, games_won, games_lost FROM players")
    rows = cursor.fetchall()
    elo_i = int(elo)
    count_above = sum(
        1 for _pid, e, w, l in rows
        if int(w) + int(l) > 0
        and (pick_league_name_for_elo(resolved_leagues, int(e)) or "").casefold() == league_name.casefold()
        and int(e) > elo_i
    )
    if matched_role_id is not None:
        label = f"<@&{matched_role_id}>"
    else:
        label = f"**{discord.utils.escape_markdown(league_name)}**"
    return f"{first_place} League: {label} (#{count_above + 1})"


# ---------------------------------------------------------------------------
# Announce channel helpers (physical guild_id, stored in server_local_announce)
# ---------------------------------------------------------------------------

def _announce_migrated_key(guild_id: int) -> str:
    return f"announce_migrated:{int(guild_id)}"


def _ensure_local_announce_migrated(guild_id: int) -> None:
    """One-time legacy migration from settings.league_announce_channel_ids.

    Never reads Primary's settings for a linked secondary, never creates a
    phantom Elo DB, and marks migration complete so removing the last channel
    with -lrannounce never resurrects old settings.
    """
    gid = int(guild_id)
    if is_linked_secondary(gid):
        return
    meta_key = _announce_migrated_key(gid)
    if get_meta(meta_key) == "1":
        return

    existing_local = get_local_announce_channel_ids(gid)
    if existing_local:
        set_meta(meta_key, "1")
        return

    if not db_exists(gid):
        return

    legacy_ids: list[int] = []
    with db_connection(gid) as (_conn, cursor):
        cursor.execute(
            "SELECT league_announce_channel_ids, league_announce_channel_id FROM settings WHERE guild_id=?",
            (gid,),
        )
        row = cursor.fetchone()
    if row:
        ids_json, legacy = row[0], row[1]
        if ids_json:
            try:
                legacy_ids = [int(x) for x in json.loads(ids_json)]
            except (json.JSONDecodeError, TypeError, ValueError):
                legacy_ids = []
        elif legacy is not None:
            legacy_ids = [int(legacy)]

    if legacy_ids:
        set_local_announce_channel_ids(gid, legacy_ids)
    set_meta(meta_key, "1")


def get_league_announce_channel_ids(guild_id: int) -> list[int]:
    gid = int(guild_id)
    _ensure_local_announce_migrated(gid)
    return get_local_announce_channel_ids(gid)


def add_league_announce_channel_id(guild_id: int, channel_id: int) -> None:
    gid = int(guild_id)
    _ensure_local_announce_migrated(gid)
    add_local_announce_channel_id(gid, int(channel_id))
    set_meta(_announce_migrated_key(gid), "1")


def remove_league_announce_channel_id(guild_id: int, channel_id: int) -> bool:
    gid = int(guild_id)
    _ensure_local_announce_migrated(gid)
    removed = remove_local_announce_channel_id(gid, int(channel_id))
    if removed or not is_linked_secondary(gid):
        set_meta(_announce_migrated_key(gid), "1")
    return removed


def ensure_local_announce_migrated(guild_id: int) -> None:
    """Public hook to migrate legacy local announce channels before linking."""
    _ensure_local_announce_migrated(guild_id)


def get_league_announce_channels(guild: discord.Guild) -> list[discord.TextChannel]:
    """Resolve saved announce-channel IDs into actual TextChannel objects for the guild."""
    return [
        ch for ch in (guild.get_channel(cid) for cid in get_league_announce_channel_ids(guild.id))
        if isinstance(ch, discord.TextChannel)
    ]


# ---------------------------------------------------------------------------
# Role sync helpers
# ---------------------------------------------------------------------------

def _build_effective_leagues(
    guild: discord.Guild,
    leagues: list[tuple[str, int | None, int | None, str, str, int | None]],
) -> tuple[
    list[tuple[str, int | None, int | None, str, str, int | None]],
    set[int],
    dict[int, str],
    dict[int, int],
    list[str],
]:
    """
    Filter leagues that have a valid role and build lookup structures.
    Returns (effective_leagues, league_role_ids, role_id_to_name, role_rank, missing_names).
    """
    role_by_id = {r.id: r for r in guild.roles}
    effective_leagues = []
    league_role_ids: set[int] = set()
    role_id_to_name: dict[int, str] = {}
    role_rank: dict[int, int] = {}
    missing_names: list[str] = []

    for name, min_elo, max_elo, min_kind, max_kind, role_id in leagues:
        if role_id is None or role_id not in role_by_id:
            missing_names.append(name)
            continue
        effective_leagues.append((name, min_elo, max_elo, min_kind, max_kind, role_id))
        league_role_ids.add(role_id)
        role_id_to_name[role_id] = name

    for idx, (*_, rid) in enumerate(effective_leagues):
        if rid is not None:
            role_rank[rid] = idx

    return effective_leagues, league_role_ids, role_id_to_name, role_rank, missing_names


async def _sync_member_role(
    guild: discord.Guild,
    member: discord.Member,
    elo: int,
    games_won: int,
    games_lost: int,
    effective_leagues: list[tuple[str, int | None, int | None, str, str, int | None]],
    league_role_ids: set[int],
    role_id_to_name: dict[int, str],
    role_rank: dict[int, int],
    announce_channels: list[discord.TextChannel],
    discovered_role_ids: set[str],
    *,
    silent: bool = False,
    league_changes_file: str | None = None,
) -> tuple[int, list[tuple[int, int]], list[tuple[int, int]]]:
    """Sync role for a single member. Returns (changed, added_log, removed_log).

    Args:
        silent: If True, skip sending individual league-change notifications to
                announce channels. Used when called from -decay to avoid spam.
        league_changes_file: If provided (a file path), every time a league
                change (promote/demote) is detected, a line is appended to this
                file with the member's bold display name and the league
                transition. After all members are processed the caller reads
                this file and sends a single consolidated message.
    """
    role_by_id = {r.id: r for r in guild.roles}

    total_games = int(games_won) + int(games_lost)
    desired_role_id = (
        None if total_games <= 0
        else pick_league_role_id_for_elo(effective_leagues, int(elo))
    )
    desired_role = role_by_id.get(desired_role_id) if desired_role_id else None
    if desired_role_id:
        discovered_name = role_id_to_name.get(desired_role_id)
        if discovered_name:
            discovered_role_ids.add(discovered_name)

    current_league_roles = [r for r in member.roles if r.id in league_role_ids]
    to_remove = [r for r in current_league_roles if not desired_role or r.id != desired_role.id]
    to_add = [desired_role] if desired_role and desired_role not in member.roles else []

    if not to_remove and not to_add:
        return 0, [], []

    me = guild.me
    if not me or not me.guild_permissions.manage_roles:
        return 0, [], []
    if desired_role and desired_role >= me.top_role:
        return 0, [], []
    if any(r >= me.top_role for r in to_remove):
        return 0, [], []

    removed_log = [(member.id, r.id) for r in to_remove]
    added_log = [(member.id, to_add[0].id)] if to_add else []

    async def _do_with_retry(coro_fn, max_retries: int = 3):
        """Call coro_fn(), retrying on 429 with exponential backoff."""
        delay = 1.0
        for attempt in range(max_retries):
            try:
                await coro_fn()
                return
            except discord.HTTPException as e:
                if e.status == 429 and attempt < max_retries - 1:
                    retry_after = float(getattr(e, "retry_after", delay))
                    await asyncio.sleep(max(retry_after, delay))
                    delay *= 2
                else:
                    raise

    try:
        if to_remove:
            await _do_with_retry(
                lambda: member.remove_roles(*to_remove, reason="League sync by Elo")
            )
        if to_add:
            await _do_with_retry(
                lambda: member.add_roles(*to_add, reason="League sync by Elo")
            )

        if to_remove and to_add:
            old_role = to_remove[0]
            new_role = to_add[0]
            old_name = role_id_to_name.get(old_role.id, old_role.name)
            new_name = role_id_to_name.get(new_role.id, new_role.name)

            if league_changes_file is not None:
                # Write the change to the temp file so the caller can send a
                # single consolidated message after all members are processed.
                with open(league_changes_file, "a", encoding="utf-8") as f:
                    f.write(f"**{member.display_name}**: {old_name} -> {new_name}\n")
            elif not silent and announce_channels:
                change_word = "promoted" if role_rank.get(new_role.id, 0) > role_rank.get(old_role.id, 0) else "demoted"
                msg = f"{member.mention} has been {change_word} from **{old_name}** to **{new_name}**."
                for ch in announce_channels:
                    try:
                        await ch.send(msg)
                    except Exception:
                        pass

        return 1, added_log, removed_log
    except Exception:
        logger.exception("Failed to sync roles for member %s", member.id)
        return 0, [], []


async def sync_league_roles(
    guild: discord.Guild,
    player_ids: list[int] | None = None,
    *,
    silent: bool = False,
    league_changes_file: str | None = None,
) -> tuple[int, list[str], list[tuple[int, int]], list[tuple[int, int]]]:
    """
    Assign/remove league roles based on Elo.

    Args:
        guild: Discord guild to sync.
        player_ids: If provided, only sync those players (e.g. after a report
                    match, only the 2 involved players need syncing instead of
                    the whole guild). If None, sync everyone.
        silent: If True, skip sending individual league-change notifications
                to announce channels. Used when called from -decay to avoid
                spamming the bot.
        league_changes_file: If provided (a file path), every league change
                detected during this sync is appended to the file as a line
                with the member's bold display name and league transition.
                After sync completes, the caller reads this file and sends
                a single consolidated message.

    Returns:
        (updated_count, missing_role_names, added_log, removed_log)
    """
    leagues_full = get_leagues_for_guild(guild.id)
    leagues = [(n, mi, ma, mik, mak, rid) for (n, mi, ma, mik, mak, rid, _d) in leagues_full]
    if not leagues:
        return 0, [], [], []

    effective_leagues, league_role_ids, role_id_to_name, role_rank, missing_names = (
        _build_effective_leagues(guild, leagues)
    )
    if not effective_leagues:
        return 0, missing_names, [], []

    # Fetch player data from DB -- only the specified players if given
    with db_connection(guild.id) as (conn, cursor):
        if player_ids:
            placeholders = ",".join("?" * len(player_ids))
            cursor.execute(
                f"SELECT id, elo, games_won, games_lost FROM players WHERE id IN ({placeholders})",
                [str(pid) for pid in player_ids],
            )
        else:
            cursor.execute("SELECT id, elo, games_won, games_lost FROM players")
        players = cursor.fetchall()

    announce_channels = get_league_announce_channels(guild)

    discovered_league_names: set[str] = set()

    # Full sync (decay, lapply, ...): sequential + small delay between each
    # member to avoid 429s from KataProxy when there are many players.
    # Partial sync (after reporting a match, 1-2 people): parallel is fine.
    is_full_sync = player_ids is None
    # Delay (seconds) between each role operation during a full sync.
    _FULL_SYNC_DELAY = 0.5
    # After a 429 (once already retried inside _sync_member_role), wait longer before retrying the member
    _RETRY_BACKOFF = 5.0
    _MAX_MEMBER_RETRIES = 3

    async def _process_one(pid_raw, elo, gw, gl) -> tuple[int, list, list]:
        try:
            uid = int(pid_raw)
        except (ValueError, TypeError):
            return 0, [], []
        try:
            member = guild.get_member(uid) or await guild.fetch_member(uid)
        except Exception:
            return 0, [], []
        return await _sync_member_role(
            guild, member, elo, gw, gl,
            effective_leagues, league_role_ids, role_id_to_name, role_rank,
            announce_channels, discovered_league_names,
            silent=silent,
            league_changes_file=league_changes_file,
        )

    if is_full_sync:
        # Fully sequential with a retry queue -- ensures every member gets processed
        all_results: list[tuple[int, list, list]] = []
        pending = list(players)  # [(pid, elo, gw, gl), ...]

        for attempt in range(_MAX_MEMBER_RETRIES):
            failed = []
            for pid_raw, elo, gw, gl in pending:
                try:
                    result = await _process_one(pid_raw, elo, gw, gl)
                    all_results.append(result)
                    if result[0]:
                        # Role change succeeded -> small delay before the next member
                        await asyncio.sleep(_FULL_SYNC_DELAY)
                except discord.HTTPException as e:
                    if e.status == 429:
                        failed.append((pid_raw, elo, gw, gl))
                        retry_after = float(getattr(e, "retry_after", _RETRY_BACKOFF))
                        await asyncio.sleep(max(retry_after, _RETRY_BACKOFF))
                    else:
                        logger.exception("HTTPException syncing member %s", pid_raw)
                        all_results.append((0, [], []))
                except Exception:
                    logger.exception("Unexpected error syncing member %s", pid_raw)
                    all_results.append((0, [], []))

            pending = failed
            if not pending:
                break
            # Members still failed -> wait longer before the next retry round
            if attempt < _MAX_MEMBER_RETRIES - 1:
                await asyncio.sleep(_RETRY_BACKOFF * (attempt + 2))

        results = all_results
    else:
        # Partial sync: parallel with semaphore(5), faster for 1-2 people
        semaphore = asyncio.Semaphore(5)

        async def _process_one_guarded(pid_raw, elo, gw, gl):
            async with semaphore:
                return await _process_one(pid_raw, elo, gw, gl)

        results = await asyncio.gather(
            *(_process_one_guarded(pid, elo, gw, gl) for pid, elo, gw, gl in players),
            return_exceptions=False,
        )

    # Persist discovered leagues by name (works across Primary and Linked servers)
    if discovered_league_names:
        with db_connection(guild.id) as (conn, cursor):
            cursor.executemany(
                "UPDATE leagues SET discovered=1 WHERE name=?",
                [(lname,) for lname in discovered_league_names],
            )
            conn.commit()

    changed, added_all, removed_all = 0, [], []
    for c, adds, rems in results:
        changed += c
        added_all.extend(adds)
        removed_all.extend(rems)

    return changed, missing_names, added_all, removed_all


# ---------------------------------------------------------------------------
# Cross-server provisioning, cleanup, reconciliation & single-server announce
# ---------------------------------------------------------------------------

async def _resolve_member_in_guild(
    guild: discord.Guild, user_id: int
) -> discord.Member | None:
    member = guild.get_member(user_id)
    if member is not None:
        return member
    try:
        return await guild.fetch_member(user_id)
    except Exception:
        return None


async def _cleanup_single_secondary_role(
    secondary_guild: discord.Guild,
    role: discord.Role | None,
    *,
    created_by_bot: bool,
    reason: str,
    delay: float = 0.25,
    db_guild_id: int | None = None,
) -> bool:
    """Clean up one mapped secondary role. Returns True if fully cleaned (or
    already absent on Discord), False if blocked by permissions/hierarchy or
    an API error so the caller can retain the DB mapping for retry."""
    if role is None:
        return True
    me = getattr(secondary_guild, "me", None)
    if me is None or not getattr(me.guild_permissions, "manage_roles", False):
        return False
    top_role = getattr(me, "top_role", None)
    if top_role is not None and role >= top_role:
        logger.warning(
            "Skipping cleanup of role %s (%s) in guild %s: above bot top role",
            role.name, role.id, secondary_guild.id,
        )
        return False

    if created_by_bot:
        try:
            await _retry_discord_op(lambda: role.delete(reason=reason))
            if delay > 0:
                await asyncio.sleep(delay)
            return True
        except discord.NotFound:
            return True
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "Failed to delete bot-created role %s in guild %s",
                role.id, secondary_guild.id,
            )
            return False

    # Pre-existing role (created_by_bot == False): strip from members, NEVER delete
    members_by_id: dict[int, discord.Member] = {}
    for m in list(getattr(role, "members", []) or []):
        members_by_id[m.id] = m

    # Fallback check against registered DB players in case cache is partial
    lookup_gid = secondary_guild.id if db_guild_id is None else int(db_guild_id)
    is_chunked = getattr(secondary_guild, "chunked", True)
    if db_exists(lookup_gid):
        with db_connection(lookup_gid) as (_conn, cursor):
            cursor.execute("SELECT id FROM players")
            db_pids = [row[0] for row in cursor.fetchall()]
        for pid_raw in db_pids:
            try:
                uid = int(pid_raw)
            except (TypeError, ValueError):
                continue
            if uid in members_by_id:
                continue
            m = secondary_guild.get_member(uid)
            if m is None and not is_chunked and hasattr(secondary_guild, "fetch_member"):
                m = await _resolve_member_in_guild(secondary_guild, uid)
                if delay > 0:
                    await asyncio.sleep(min(delay, 0.1))
            if m is not None and role in getattr(m, "roles", []):
                members_by_id[uid] = m

    all_ok = True
    for member in members_by_id.values():
        try:
            await _retry_discord_op(lambda m=member: m.remove_roles(role, reason=reason))
            if delay > 0:
                await asyncio.sleep(delay)
        except discord.NotFound:
            continue
        except asyncio.CancelledError:
            raise
        except Exception:
            all_ok = False
            logger.exception(
                "Failed to remove pre-existing league role %s from member %s in guild %s",
                role.id, member.id, secondary_guild.id,
            )
    return all_ok


async def _provision_secondary_league_roles_unlocked(
    bot,
    primary_guild_id: int,
    secondary_guild: discord.Guild,
    *,
    delay: float = 0.25,
    backfill: bool = True,
    require_active: bool = False,
) -> dict[str, int]:
    """Create/map Primary's leagues on secondary_guild and silently backfill members."""
    if require_active and not is_server_active(secondary_guild.id):
        return {"created": 0, "reused": 0, "failed": 0, "backfilled": 0}

    leagues = get_leagues(primary_guild_id) if db_exists(primary_guild_id) else []
    if not leagues:
        return {"created": 0, "reused": 0, "failed": 0, "backfilled": 0}

    primary_guild = bot.get_guild(primary_guild_id) if bot else None
    primary_roles = (
        {r.id: r for r in primary_guild.roles} if primary_guild is not None else {}
    )
    existing_db = {
        r["league_name"].casefold(): r
        for r in get_server_league_roles(secondary_guild.id)
    }
    sec_roles_by_id = {r.id: r for r in secondary_guild.roles}
    sec_roles_by_lower = {r.name.casefold(): r for r in secondary_guild.roles}
    me = getattr(secondary_guild, "me", None)
    bot_top_role = getattr(me, "top_role", None) if me is not None else None

    created = 0
    reused = 0
    failed = 0

    for name, _mi, _ma, _mik, _mak, primary_role_id, _disc in leagues:
        # Abort immediately if the secondary server was unlinked or shut down mid-provisioning
        if resolve_canonical_guild_id(secondary_guild.id) != int(primary_guild_id) or (
            require_active and not is_server_active(secondary_guild.id)
        ):
            logger.info(
                "Aborting league role provisioning for guild %s: no longer linked/active for %s",
                secondary_guild.id, primary_guild_id,
            )
            return {
                "created": created,
                "reused": reused,
                "failed": failed,
                "backfilled": 0,
            }

        prev = existing_db.get(name.casefold())
        # Prefer the already-tracked role_id over name-matching so duplicate
        # role names on Discord never rebind/orphan a bot-created league role.
        existing = (
            sec_roles_by_id.get(prev["role_id"])
            if prev is not None and prev.get("role_id") in sec_roles_by_id
            else sec_roles_by_lower.get(name.casefold())
        )
        if existing is not None:
            if resolve_canonical_guild_id(secondary_guild.id) != int(primary_guild_id) or (
                require_active and not is_server_active(secondary_guild.id)
            ):
                return {"created": created, "reused": reused, "failed": failed, "backfilled": 0}
            keep_created_flag = bool(
                prev is not None
                and prev["role_id"] == existing.id
                and prev["created_by_bot"]
            )
            upsert_server_league_role(
                secondary_guild.id, name, existing.id, created_by_bot=keep_created_flag
            )
            reused += 1
            if bot_top_role is not None and existing >= bot_top_role:
                logger.warning(
                    "Reused role '%s' in guild %s is above bot's top role",
                    existing.name, secondary_guild.id,
                )
            continue

        primary_role = primary_roles.get(primary_role_id) if primary_role_id else None
        colour = getattr(primary_role, "colour", discord.Colour.default()) if primary_role else discord.Colour.default()
        hoist = bool(getattr(primary_role, "hoist", False)) if primary_role else False

        try:
            create_task = asyncio.ensure_future(
                _retry_discord_op(
                    lambda n=name, c=colour, h=hoist: secondary_guild.create_role(
                        name=n,
                        colour=c,
                        hoist=h,
                        reason="EloBot server group league provisioning",
                    )
                )
            )
            try:
                new_role = await asyncio.shield(create_task)
            except asyncio.CancelledError:
                # If create_role already completed or completes shortly on Discord,
                # record or delete the created role so it is never orphaned.
                def _cleanup_created(t: asyncio.Future, _name=name) -> None:
                    if t.cancelled() or t.exception() is not None:
                        return
                    role_obj = t.result()
                    if resolve_canonical_guild_id(secondary_guild.id) == int(primary_guild_id):
                        upsert_server_league_role(
                            secondary_guild.id, _name, role_obj.id, created_by_bot=True
                        )
                    else:
                        try:
                            asyncio.create_task(
                                role_obj.delete(reason="EloBot server unlinked during provisioning")
                            )
                        except Exception:
                            pass

                create_task.add_done_callback(_cleanup_created)
                raise

            if resolve_canonical_guild_id(secondary_guild.id) != int(primary_guild_id):
                try:
                    await new_role.delete(reason="EloBot server unlinked during provisioning")
                except Exception:
                    pass
                return {"created": created, "reused": reused, "failed": failed, "backfilled": 0}
            sec_roles_by_id[new_role.id] = new_role
            sec_roles_by_lower[name.casefold()] = new_role
            upsert_server_league_role(
                secondary_guild.id, name, new_role.id, created_by_bot=True
            )
            created += 1
            if delay > 0:
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "Failed to provision league role '%s' in guild %s",
                name, secondary_guild.id,
            )
            failed += 1

    backfilled = 0
    if (
        backfill
        and resolve_canonical_guild_id(secondary_guild.id) == int(primary_guild_id)
        and (not require_active or is_server_active(secondary_guild.id))
    ):
        try:
            backfilled, _missing, _adds, _rems = await sync_league_roles(
                secondary_guild, silent=True
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "Silent backfill failed for secondary guild %s", secondary_guild.id
            )

    return {
        "created": created,
        "reused": reused,
        "failed": failed,
        "backfilled": backfilled,
    }


async def provision_secondary_league_roles(
    bot,
    primary_guild_id: int,
    secondary_guild: discord.Guild,
    *,
    delay: float = 0.25,
    backfill: bool = True,
    require_active: bool = False,
) -> dict[str, int]:
    """Create/map Primary's leagues on secondary_guild and silently backfill members."""
    async with _get_guild_sync_lock(secondary_guild.id):
        return await _provision_secondary_league_roles_unlocked(
            bot,
            primary_guild_id,
            secondary_guild,
            delay=delay,
            backfill=backfill,
            require_active=require_active,
        )


async def cleanup_secondary_league_roles(
    bot,
    secondary_guild: discord.Guild,
    *,
    delay: float = 0.25,
    reason: str = "Left EloBot server group",
    db_guild_id: int | None = None,
) -> int:
    """Clean up mapped league roles on secondary_guild respecting created_by_bot.

    Only deletes a tracking row from ``server_league_roles`` once that role was
    actually cleaned (or no longer exists on Discord), retaining failed or
    hierarchy-blocked rows so they are never silently orphaned.
    """
    async with _get_guild_sync_lock(secondary_guild.id):
        rows = get_server_league_roles(secondary_guild.id)
        role_by_id = {r.id: r for r in secondary_guild.roles}
        cleaned = 0

        for row in rows:
            role = role_by_id.get(row["role_id"])
            ok = await _cleanup_single_secondary_role(
                secondary_guild,
                role,
                created_by_bot=row["created_by_bot"],
                reason=reason,
                delay=delay,
                db_guild_id=db_guild_id,
            )
            if ok:
                delete_server_league_role(secondary_guild.id, row["league_name"])
                cleaned += 1

        return cleaned


async def reconcile_secondary_on_start(
    bot,
    secondary_guild: discord.Guild,
    *,
    delay: float = 0.25,
    require_active: bool = False,
) -> dict[str, int]:
    """Reconcile a linked secondary's league roles & members when re-activated via /start."""
    async with _get_guild_sync_lock(secondary_guild.id):
        if not is_linked_secondary(secondary_guild.id):
            return {"removed": 0, "created": 0, "reused": 0, "failed": 0, "backfilled": 0}
        if require_active and not is_server_active(secondary_guild.id):
            return {"removed": 0, "created": 0, "reused": 0, "failed": 0, "backfilled": 0, "stripped_stale": 0}

        primary_id = resolve_canonical_guild_id(secondary_guild.id)
        primary_leagues = get_leagues(primary_id) if db_exists(primary_id) else []
        primary_names = {row[0].casefold() for row in primary_leagues}
        primary_guild = bot.get_guild(primary_id) if bot else None
        primary_roles = (
            {r.id: r for r in primary_guild.roles} if primary_guild is not None else {}
        )
        primary_by_name = {row[0].casefold(): row for row in primary_leagues}

        existing_mappings = get_server_league_roles(secondary_guild.id)
        role_by_id = {r.id: r for r in secondary_guild.roles}

        removed = 0
        for row in existing_mappings:
            if resolve_canonical_guild_id(secondary_guild.id) != primary_id or (
                require_active and not is_server_active(secondary_guild.id)
            ):
                return {"removed": removed, "created": 0, "reused": 0, "failed": 0, "backfilled": 0, "stripped_stale": 0}
            lname_lower = row["league_name"].casefold()
            role = role_by_id.get(row["role_id"])
            if lname_lower not in primary_names:
                ok = await _cleanup_single_secondary_role(
                    secondary_guild,
                    role,
                    created_by_bot=row["created_by_bot"],
                    reason="EloBot league removed on Primary server",
                    delay=delay,
                    db_guild_id=primary_id,
                )
                if ok:
                    delete_server_league_role(secondary_guild.id, row["league_name"])
                    removed += 1
            elif role is None:
                # Mapped role was deleted manually on secondary -> clear stale mapping so provisioning recreates it
                delete_server_league_role(secondary_guild.id, row["league_name"])
            elif row["created_by_bot"]:
                # Sync colour / hoist changes for bot-created roles
                p_row = primary_by_name.get(lname_lower)
                p_role = primary_roles.get(p_row[5]) if (p_row and p_row[5]) else None
                if p_role is not None:
                    p_colour = getattr(p_role, "colour", None)
                    p_hoist = getattr(p_role, "hoist", None)
                    if (
                        p_colour is not None
                        and (getattr(role, "colour", None) != p_colour or getattr(role, "hoist", None) != p_hoist)
                        and hasattr(role, "edit")
                    ):
                        if resolve_canonical_guild_id(secondary_guild.id) != primary_id or (
                            require_active and not is_server_active(secondary_guild.id)
                        ):
                            return {"removed": removed, "created": 0, "reused": 0, "failed": 0, "backfilled": 0, "stripped_stale": 0}
                        try:
                            await _retry_discord_op(
                                lambda r=role, c=p_colour, h=bool(p_hoist): r.edit(
                                    colour=c,
                                    hoist=h,
                                    reason="EloBot league sync from Primary",
                                )
                            )
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            pass

        if resolve_canonical_guild_id(secondary_guild.id) != primary_id or (
            require_active and not is_server_active(secondary_guild.id)
        ):
            return {"removed": removed, "created": 0, "reused": 0, "failed": 0, "backfilled": 0, "stripped_stale": 0}

        stats = await _provision_secondary_league_roles_unlocked(
            bot,
            primary_id,
            secondary_guild,
            delay=delay,
            backfill=True,
            require_active=require_active,
        )
        stats["removed"] = removed

        if resolve_canonical_guild_id(secondary_guild.id) != primary_id or (
            require_active and not is_server_active(secondary_guild.id)
        ):
            stats["stripped_stale"] = 0
            return stats

        # Strip stale league roles from members who are no longer active registered
        # players (for example, after Primary ran season-end -c_reg while this
        # secondary server was shut down and the players table is now empty).
        active_player_ids: set[int] = set()
        if db_exists(primary_id):
            with db_connection(primary_id) as (_conn, cursor):
                cursor.execute("SELECT id, games_won, games_lost FROM players")
                for pid_raw, gw, gl in cursor.fetchall():
                    try:
                        if int(gw) + int(gl) > 0:
                            active_player_ids.add(int(pid_raw))
                    except (TypeError, ValueError):
                        continue

        me = getattr(secondary_guild, "me", None)
        can_manage = me is not None and getattr(me.guild_permissions, "manage_roles", False)
        bot_top_role = getattr(me, "top_role", None) if me is not None else None
        stripped_stale = 0

        if can_manage:
            fresh_role_by_id = {r.id: r for r in secondary_guild.roles}
            for row in get_server_league_roles(secondary_guild.id):
                if resolve_canonical_guild_id(secondary_guild.id) != primary_id or (
                    require_active and not is_server_active(secondary_guild.id)
                ):
                    break
                role = fresh_role_by_id.get(row["role_id"])
                if role is None:
                    continue
                if bot_top_role is not None and role >= bot_top_role:
                    continue
                for member in list(getattr(role, "members", []) or []):
                    if resolve_canonical_guild_id(secondary_guild.id) != primary_id or (
                        require_active and not is_server_active(secondary_guild.id)
                    ):
                        break
                    if member.id in active_player_ids:
                        continue
                    try:
                        await _retry_discord_op(
                            lambda m=member, r=role: m.remove_roles(
                                r, reason="EloBot league reconcile on /start"
                            )
                        )
                        stripped_stale += 1
                        if delay > 0:
                            await asyncio.sleep(delay)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.exception(
                            "Failed to strip stale league role %s from member %s in guild %s",
                            role.id, member.id, secondary_guild.id,
                        )

        stats["stripped_stale"] = stripped_stale
        return stats


async def reconcile_primary_on_start(
    bot,
    guild: discord.Guild,
    *,
    delay: float = 0.25,
    require_active: bool = False,
) -> dict[str, int]:
    """Silently reconcile league roles when a Primary/standalone server re-activates via /start."""
    if is_linked_secondary(guild.id):
        return {"synced": 0, "stripped_stale": 0}
    if require_active and not is_server_active(guild.id):
        return {"synced": 0, "stripped_stale": 0}

    has_db = db_exists(guild.id)
    leagues = get_leagues(guild.id) if has_db else []
    pending_strip_ids = set(get_pending_primary_strip_roles(guild.id))
    if not leagues and not pending_strip_ids:
        return {"synced": 0, "stripped_stale": 0}

    synced = 0
    if leagues:
        try:
            synced, _missing, _adds, _rems = await sync_league_roles(guild, silent=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Silent role sync failed on /start for guild %s", guild.id)

    if require_active and not is_server_active(guild.id):
        return {"synced": synced, "stripped_stale": 0}

    active_player_ids: set[int] = set()
    if has_db:
        with db_connection(guild.id) as (_conn, cursor):
            cursor.execute("SELECT id, games_won, games_lost FROM players")
            for pid_raw, gw, gl in cursor.fetchall():
                try:
                    if int(gw) + int(gl) > 0:
                        active_player_ids.add(int(pid_raw))
                except (TypeError, ValueError):
                    continue

    me = getattr(guild, "me", None)
    can_manage = me is not None and getattr(me.guild_permissions, "manage_roles", False)
    bot_top_role = getattr(me, "top_role", None) if me is not None else None
    stripped_stale = 0

    if can_manage:
        role_by_id = {r.id: r for r in guild.roles}
        league_role_ids = {row[5] for row in leagues if row[5] is not None}

        # 1. Strip active league roles from members who are no longer active registered players
        for rid in league_role_ids:
            if require_active and not is_server_active(guild.id):
                break
            role = role_by_id.get(rid)
            if role is None:
                continue
            if bot_top_role is not None and role >= bot_top_role:
                continue
            for member in list(getattr(role, "members", []) or []):
                if require_active and not is_server_active(guild.id):
                    break
                if member.id in active_player_ids:
                    continue
                try:
                    await member.remove_roles(
                        role, reason="EloBot league reconcile on /start"
                    )
                    stripped_stale += 1
                    if delay > 0:
                        await asyncio.sleep(delay)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception(
                        "Failed to strip stale league role %s from member %s in guild %s",
                        role.id, member.id, guild.id,
                    )

        # 2. Strip roles removed by -lclear / -ladd / -ledit Mode 2 while Primary was shut down.
        # Only remove role IDs from the persistent queue once completely stripped (or gone / re-active),
        # so hierarchy-blocked, API-failed, or concurrently queued roles are never silently lost.
        resolved_strip_ids: set[int] = set(pending_strip_ids & league_role_ids)
        for rid in sorted(pending_strip_ids - league_role_ids):
            if require_active and not is_server_active(guild.id):
                break
            role = role_by_id.get(rid)
            if role is None:
                resolved_strip_ids.add(rid)
                continue
            if bot_top_role is not None and role >= bot_top_role:
                logger.warning(
                    "Deferring strip of cleared role %s (%s) in guild %s: above bot top role",
                    role.name, role.id, guild.id,
                )
                continue
            role_failed = False
            for member in list(getattr(role, "members", []) or []):
                if require_active and not is_server_active(guild.id):
                    role_failed = True
                    break
                try:
                    await member.remove_roles(
                        role, reason="EloBot deferred league clear on /start"
                    )
                    stripped_stale += 1
                    if delay > 0:
                        await asyncio.sleep(delay)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    role_failed = True
                    logger.exception(
                        "Failed to strip deferred cleared role %s from member %s in guild %s",
                        role.id, member.id, guild.id,
                    )
            if not role_failed:
                resolved_strip_ids.add(rid)

        if resolved_strip_ids:
            remove_pending_primary_strip_roles(guild.id, resolved_strip_ids)

    return {"synced": synced, "stripped_stale": stripped_stale}


async def propagate_primary_league_changes(
    bot,
    primary_guild: discord.Guild,
    *,
    clear_all: bool = False,
    delay: float = 0.25,
) -> int:
    """Propagate -ladd / -ledit / -lapply / -lclear changes to all active linked servers.

    Registers each secondary's propagation inside ``_secondary_sync_tasks[lid]``
    and enforces ``require_active=True`` so ``/shutdown``, leave/kick/disband,
    or a newer propagation can cancel it cleanly without racing.
    """
    linked_ids = get_linked_guild_ids(primary_guild.id)
    if not linked_ids or bot is None:
        return 0

    processed = 0
    for lid in linked_ids:
        if not is_server_active(lid):
            try:
                await cancel_secondary_sync_task(lid)
            except Exception:
                logger.exception("Failed to cancel in-flight sync task for linked guild %s", lid)
            continue
        sec_guild = bot.get_guild(lid)
        if sec_guild is None:
            continue

        async def _prop_one(sg=sec_guild) -> None:
            if clear_all:
                await cleanup_secondary_league_roles(
                    bot,
                    sg,
                    delay=delay,
                    reason="Leagues cleared on Primary server",
                )
            else:
                await reconcile_secondary_on_start(
                    bot, sg, delay=delay, require_active=True
                )

        task = register_secondary_sync_task(lid, _prop_one())
        try:
            await task
            processed += 1
        except asyncio.CancelledError:
            cur = asyncio.current_task()
            if cur is not None and cur.cancelling():
                raise
            logger.info(
                "Propagation to linked guild %s was canceled/superseded", lid
            )
        except Exception:
            logger.exception(
                "Failed to propagate Primary league changes to linked guild %s", lid
            )
    return processed


async def sync_league_roles_for_group(
    bot,
    report_guild: discord.Guild,
    *,
    player_ids: list[int] | None = None,
    player_transitions: dict[int, tuple[int, int, int, int, str]] | None = None,
    silent: bool = False,
    league_changes_file: str | None = None,
    include_inactive_report_guild: bool = False,
) -> None:
    """Sync league roles across all active servers in the group and announce once.

    Args:
        report_guild: The Discord guild where the Elo change was triggered.
        player_ids: Targeted player IDs to sync (or None for full sync).
        player_transitions: Mapping of
            ``player_id -> (old_elo, old_total_games, new_elo, new_total_games, player_name)``.
            When provided and ``not silent``, league changes are computed purely from
            Elo + total games (preventing false promotions/demotions on a player's
            first match when ``old_total_games == 0``) and announced strictly once to
            ``report_guild``'s local ``-lannounce`` channel(s) (falling back to
            Primary's ``-lannounce`` only if ``report_guild`` has none configured and
            Primary is active).
        include_inactive_report_guild: When True (e.g. automatic monthly decay),
            still syncs ``report_guild``'s own Discord roles even if it is shut down.
    """
    group_guild_ids = get_group_guild_ids(report_guild.id)

    # Standalone fast-path when caller didn't pass Elo transitions
    if len(group_guild_ids) == 1 and player_transitions is None:
        if (
            is_server_active(report_guild.id)
            or include_inactive_report_guild
            or league_changes_file is not None
        ):
            await sync_league_roles(
                report_guild,
                player_ids=player_ids,
                silent=silent,
                league_changes_file=league_changes_file,
            )
        return

    target_ids = (
        list(player_transitions.keys())
        if player_transitions is not None and player_ids is None
        else player_ids
    )

    # 1. Silently fan-out Discord role updates to all active guilds in the group
    for gid in group_guild_ids:
        allow_inactive = gid == report_guild.id and (
            include_inactive_report_guild or league_changes_file is not None
        )
        if not is_server_active(gid) and not allow_inactive:
            continue
        guild_obj = (
            report_guild
            if gid == report_guild.id
            else (bot.get_guild(gid) if bot is not None else None)
        )
        if guild_obj is None:
            continue
        try:
            await sync_league_roles(
                guild_obj,
                player_ids=target_ids,
                silent=True,
                league_changes_file=league_changes_file if gid == report_guild.id else None,
            )
        except Exception:
            logger.exception("Group role sync failed for guild %s", gid)

    # 2. Elo-based single-server announcement + discovery update
    if silent or not player_transitions:
        return

    leagues = get_leagues(report_guild.id)
    if not leagues:
        return
    league_rank = {row[0].casefold(): idx for idx, row in enumerate(leagues)}

    # Pick at most ONE destination guild: report_guild first, else Primary fallback
    dest_guild: discord.Guild | None = None
    dest_channels: list[discord.TextChannel] = []
    if is_server_active(report_guild.id):
        chans = get_league_announce_channels(report_guild)
        if chans:
            dest_guild = report_guild
            dest_channels = chans

    if not dest_channels:
        primary_id = resolve_canonical_guild_id(report_guild.id)
        if primary_id != report_guild.id and is_server_active(primary_id) and bot is not None:
            primary_guild = bot.get_guild(primary_id)
            if primary_guild is not None:
                chans = get_league_announce_channels(primary_guild)
                if chans:
                    dest_guild = primary_guild
                    dest_channels = chans

    discovered_names: set[str] = set()
    for pid, (old_elo, old_games, new_elo, new_games, pname) in player_transitions.items():
        new_league = None if int(new_games) <= 0 else pick_league_name_for_elo(leagues, int(new_elo))
        if new_league is not None:
            discovered_names.add(new_league)

        # First-match guard: players with 0 prior games had no league -> never announce
        old_league = None if int(old_games) <= 0 else pick_league_name_for_elo(leagues, int(old_elo))
        if (
            old_league is None
            or new_league is None
            or old_league.casefold() == new_league.casefold()
        ):
            continue

        if not dest_channels or dest_guild is None:
            continue

        member = await _resolve_member_in_guild(dest_guild, int(pid))
        if member is not None:
            who = member.mention
        else:
            who = f"**{discord.utils.escape_markdown(pname)}**"

        change_word = (
            "promoted"
            if league_rank.get(new_league.casefold(), 0) > league_rank.get(old_league.casefold(), 0)
            else "demoted"
        )
        msg = f"{who} has been {change_word} from **{old_league}** to **{new_league}**."
        for ch in dest_channels:
            try:
                await ch.send(msg)
            except Exception:
                pass

    if discovered_names:
        with db_connection(report_guild.id) as (conn, cursor):
            cursor.executemany(
                "UPDATE leagues SET discovered=1 WHERE name=?",
                [(lname,) for lname in discovered_names],
            )
            conn.commit()


def compute_decay_league_change_lines(
    guild_id: int,
    changes: list[tuple[str, int, int, int]],
    player_info: dict[str, tuple[str, int]],
    *,
    leagues: list[tuple] | None = None,
) -> list[str]:
    """Compute formatted pre-decay vs. post-decay league change lines across
    the shared DB without writing to disk."""
    resolved_leagues = get_leagues(guild_id) if leagues is None else leagues
    if not resolved_leagues or not changes:
        return []

    lines: list[str] = []
    for player_id_raw, old_elo, new_elo, _games_this_month in changes:
        info = player_info.get(str(player_id_raw))
        if not info:
            continue
        pname, total_games = info
        if int(total_games) <= 0:
            continue
        old_league = pick_league_name_for_elo(resolved_leagues, int(old_elo))
        new_league = pick_league_name_for_elo(resolved_leagues, int(new_elo))
        if (
            old_league is None
            or new_league is None
            or old_league.casefold() == new_league.casefold()
        ):
            continue
        safe_name = discord.utils.escape_markdown(str(pname))
        lines.append(f"**{safe_name}**: {old_league} -> {new_league}")

    return lines


def write_decay_league_changes_file(
    guild_id: int,
    changes: list[tuple[str, int, int, int]],
    player_info: dict[str, tuple[str, int]],
    league_changes_file: str,
) -> int:
    """Compute pre-decay vs. post-decay league changes across the entire shared DB.

    Unlike member-cached role sync (which skips players not in Primary's guild),
    this ensures Secondary-only players on the shared leaderboard appear in the
    consolidated monthly decay league-changes summary.
    Returns the number of league transitions written.
    """
    lines = compute_decay_league_change_lines(guild_id, changes, player_info)
    if lines:
        with open(league_changes_file, "a", encoding="utf-8") as f:
            f.writelines(f"{line}\n" for line in lines)
    return len(lines)