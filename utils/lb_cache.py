"""
Leaderboard image pre-render cache.

How it works
------------
- The cache stores PNG images (bytes) for each (guild_id, category, page).
- When Elo changes (report confirm, admin edit, revert...), call
  ``invalidate(guild_id)`` to clear that guild's cache.
- The background task ``rebuild(bot, guild_id)`` re-renders all pages of
  all categories and stores them in the cache.
- When a user calls /lb, ``get()`` returns the bytes from the cache
  immediately if present; if not (first time or still rebuilding) it
  returns None and the caller renders it normally.

Thread-safety
-------------
The asyncio event loop is single-threaded so dict operations are safe as-is.
Rendering runs in a thread pool (asyncio.to_thread) so it doesn't block the loop.
"""

from __future__ import annotations

import asyncio
import io
import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import discord

logger = logging.getLogger(__name__)

# (guild_id, category, page) -> PNG bytes
_cache: dict[tuple[int, str, int], bytes] = {}

# Track in-progress rebuild tasks to avoid running two at once for the same guild
_rebuild_tasks: dict[int, asyncio.Task] = {}

# Monotonic invalidation counters so an in-flight rebuild can never write stale
# data back after invalidate() / invalidate_all() even when invoked directly.
_invalidation_gen: dict[int, int] = {}
_global_gen: int = 0

CATEGORIES = ("elo", "wins", "losses", "win_rate", "games_played_this_month")
PER_PAGE = 10

# Must match LeaderboardView._title_prefix() in cogs/leaderboard.py so a
# cache-served page is visually indistinguishable from a freshly rendered one.
LB_TITLE_PREFIX = "Leaderboard - "

CATEGORY_TITLES: dict[str, str] = {
    "elo": "Elo",
    "wins": "Wins",
    "losses": "Losses",
    "win_rate": "Win Rate",
    "games_played_this_month": "Monthly Games Played",
    "daily_streak": "Daily Streak",
    "win_streak": "Win Streak",
}

CATEGORY_STAT_HEADERS: dict[str, str] = {
    "elo": "ELO",
    "wins": "WINS",
    "losses": "LOSSES",
    "win_rate": "WIN RATE",
    "games_played_this_month": "GAMES",
    "daily_streak": "STREAK",
    "win_streak": "STREAK",
}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def _canonical(guild_id: int) -> int:
    from db.server_control_db import resolve_canonical_guild_id

    return resolve_canonical_guild_id(int(guild_id))


def get(guild_id: int, category: str, page: int) -> bytes | None:
    """Return PNG bytes from the cache, or None if not present."""
    cid = _canonical(guild_id)
    result = _cache.get((cid, category, page))
    if result is not None:
        logger.debug(
            "LB cache HIT  guild=%s category=%s page=%d  (%d bytes)",
            cid, category, page, len(result),
        )
    else:
        logger.debug(
            "LB cache MISS guild=%s category=%s page=%d",
            cid, category, page,
        )
    return result


def put(guild_id: int, category: str, page: int, png_bytes: bytes) -> None:
    """Store PNG bytes in the cache."""
    cid = _canonical(guild_id)
    _cache[(cid, category, page)] = png_bytes
    logger.debug(
        "LB cache STORE guild=%s category=%s page=%d  (%d bytes)",
        cid, category, page, len(png_bytes),
    )


def invalidate(guild_id: int) -> None:
    """Clear the cache and cancel any in-flight rebuild for both physical
    guild_id and its canonical guild ID."""
    gid = int(guild_id)
    cid = _canonical(gid)
    targets = {gid, cid}
    for target in targets:
        _invalidation_gen[target] = _invalidation_gen.get(target, 0) + 1
        task = _rebuild_tasks.pop(target, None)
        if task is not None and not task.done():
            task.cancel()
    keys = [k for k in _cache if k[0] in targets]
    for k in keys:
        del _cache[k]
    logger.debug("LB cache invalidated for guild %s (%d entries removed)", targets, len(keys))


def invalidate_all() -> None:
    """Clear the entire cache and cancel all in-flight rebuilds."""
    global _global_gen
    _global_gen += 1
    for task in list(_rebuild_tasks.values()):
        if not task.done():
            task.cancel()
    _rebuild_tasks.clear()
    _cache.clear()
    logger.debug("LB cache fully cleared")


# ---------------------------------------------------------------------------
# Rebuild helpers
# ---------------------------------------------------------------------------

def schedule_rebuild(bot: "discord.ext.commands.Bot", guild_id: int) -> None:
    """
    Schedule a cache rebuild for the guild after an Elo change.

    Cancels the previous rebuild task if it's still running (avoids a race
    condition when several matches are reported back-to-back).
    """
    cid = _canonical(guild_id)
    old = _rebuild_tasks.get(cid)
    if old and not old.done():
        logger.debug("LB cache rebuild CANCELLED (old task) for guild %s - new rebuild scheduled", cid)
        old.cancel()
    logger.debug("LB cache rebuild SCHEDULED for guild %s", cid)
    task = asyncio.create_task(_rebuild_guild(bot, cid))
    _rebuild_tasks[cid] = task


async def _rebuild_guild(bot: "discord.ext.commands.Bot", guild_id: int) -> None:
    """Re-render all pages of every category for the guild."""
    guild_id = _canonical(guild_id)
    current_task = asyncio.current_task()
    start_gen = (_global_gen, _invalidation_gen.get(guild_id, 0))
    try:
        from db.elo_db import db_connection
        from utils.rendering import render_leaderboard_image
        from utils import calculate_win_rate

        await asyncio.sleep(0)  # yield before starting to render

        def _still_valid() -> bool:
            if _canonical(guild_id) != guild_id:
                return False
            if (_global_gen, _invalidation_gen.get(guild_id, 0)) != start_gen:
                return False
            tracked = _rebuild_tasks.get(guild_id)
            if current_task is not None and tracked is not None and tracked is not current_task:
                return False
            return True

        if not _still_valid():
            logger.debug("LB cache rebuild aborted (invalidated/relinked) for guild %s", guild_id)
            return

        for category in CATEGORIES:
            if not _still_valid():
                logger.debug("LB cache rebuild aborted mid-loop for guild %s", guild_id)
                return
            try:
                entries_all = _fetch_entries(guild_id, category)
            except Exception:
                logger.exception("LB cache: failed to fetch entries for guild %s cat %s", guild_id, category)
                continue

            if not entries_all:
                continue

            total_pages = max(1, (len(entries_all) - 1) // PER_PAGE + 1)
            title = _category_title(category)

            for page in range(total_pages):
                start = page * PER_PAGE
                page_entries = [
                    (start + i + 1, name, stat)
                    for i, (name, stat) in enumerate(entries_all[start:start + PER_PAGE])
                ]
                try:
                    buf: io.BytesIO = await asyncio.to_thread(
                        render_leaderboard_image,
                        page_entries,
                        title=f"{LB_TITLE_PREFIX}{title}",
                        page=page + 1,
                        total_pages=total_pages,
                        stat_header=CATEGORY_STAT_HEADERS.get(category),
                    )
                    if not _still_valid():
                        logger.debug(
                            "LB cache rebuild discarded stale render for guild %s cat %s page %d",
                            guild_id, category, page,
                        )
                        return
                    _cache[(guild_id, category, page)] = buf.read()
                except Exception:
                    logger.exception(
                        "LB cache: render failed guild %s cat %s page %d", guild_id, category, page
                    )

        logger.debug("LB cache rebuilt for guild %s", guild_id)

    except asyncio.CancelledError:
        logger.debug("LB cache rebuild cancelled for guild %s (superseded by newer rebuild)", guild_id)
    except Exception:
        logger.exception("LB cache: unexpected error rebuilding guild %s", guild_id)
    finally:
        if current_task is not None and _rebuild_tasks.get(guild_id) is current_task:
            _rebuild_tasks.pop(guild_id, None)


def _fetch_entries(guild_id: int, category: str) -> list[tuple[str, str]]:
    """Return a sorted list of (name, stat_str) for the category, unpaginated."""
    from db.elo_db import db_connection
    from utils import calculate_win_rate

    with db_connection(guild_id) as (conn, cursor):
        if category == "elo":
            cursor.execute(
                "SELECT name, elo, games_won, games_lost FROM players ORDER BY elo DESC"
            )
            return [
                (name, str(elo))
                for name, elo, won, lost in cursor.fetchall()
                if won + lost > 0
            ]

        elif category == "wins":
            cursor.execute(
                "SELECT name, games_won FROM players ORDER BY games_won DESC"
            )
            return [(name, str(won)) for name, won in cursor.fetchall() if won > 0]

        elif category == "losses":
            cursor.execute(
                "SELECT name, games_lost FROM players ORDER BY games_lost DESC"
            )
            return [(name, str(lost)) for name, lost in cursor.fetchall() if lost > 0]

        elif category == "win_rate":
            cursor.execute("SELECT name, games_won, games_lost FROM players")
            eligible = [
                (name, calculate_win_rate(won, lost))
                for name, won, lost in cursor.fetchall()
                if won + lost >= 10
            ]
            eligible.sort(key=lambda x: x[1], reverse=True)
            return [(name, f"{wr:.2f}%") for name, wr in eligible]

        elif category == "games_played_this_month":
            cursor.execute(
                "SELECT name, games_played_this_month, games_won, games_lost "
                "FROM players ORDER BY games_played_this_month DESC"
            )
            return [
                (name, str(games))
                for name, games, won, lost in cursor.fetchall()
                if won + lost > 0
            ]

    return []


def _category_title(category: str) -> str:
    return CATEGORY_TITLES.get(category, category)