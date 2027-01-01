"""Global server control SQLite persistence layer (databases/server_control.db).

Stores cross-server control state that lives outside any individual guild's
Elo SQLite database:
- One-time migration metadata (`server_control_meta`)
- Per-server activation state (`/start`, `/shutdown`)
- Server groups (Primary + Linked Secondaries), 24h join requests, and blocklists
- Per-server league role mappings (`server_league_roles`, tracking `created_by_bot`)
- Per-server local league announcement channels (`server_local_announce`)
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from collections.abc import Iterable
from contextlib import contextmanager

from config import PRIVATE_GUILD_ID
import db.elo_db as _elo_db

_SERVER_CONTROL_DB_NAME = "server_control.db"
_migrated_control_dbs: set[str] = set()
_migrated_control_dbs_lock = threading.Lock()

REQUEST_TTL_SECONDS = 24 * 60 * 60


def _now_ts(now: int | None = None) -> int:
    return int(time.time()) if now is None else int(now)


def get_server_control_db_path() -> str:
    """Resolve databases/server_control.db dynamically via db.elo_db.DB_FOLDER."""
    return os.path.join(_elo_db.DB_FOLDER, _SERVER_CONTROL_DB_NAME)


def _run_migrations(conn: sqlite3.Connection, cursor: sqlite3.Cursor) -> None:
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS server_control_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS server_state (
            guild_id INTEGER PRIMARY KEY,
            is_active INTEGER NOT NULL DEFAULT 0,
            updated_at INTEGER,
            updated_by INTEGER
        )
        """
    )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS server_groups (
            primary_guild_id INTEGER PRIMARY KEY,
            group_name TEXT NOT NULL COLLATE NOCASE UNIQUE,
            request_channel_id INTEGER NOT NULL,
            created_at INTEGER NOT NULL
        )
        """
    )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS server_group_members (
            linked_guild_id INTEGER PRIMARY KEY,
            primary_guild_id INTEGER NOT NULL
                REFERENCES server_groups(primary_guild_id) ON DELETE CASCADE,
            joined_at INTEGER NOT NULL,
            CHECK(linked_guild_id != primary_guild_id)
        )
        """
    )
    cursor.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_server_group_members_primary
        ON server_group_members(primary_guild_id)
        """
    )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS server_group_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            requester_guild_id INTEGER NOT NULL,
            primary_guild_id INTEGER NOT NULL,
            requester_user_id INTEGER NOT NULL,
            channel_id INTEGER,
            message_id INTEGER,
            status TEXT NOT NULL
                CHECK(status IN ('pending', 'approved', 'denied', 'blocked', 'expired', 'canceled')),
            created_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL,
            handled_by INTEGER,
            handled_at INTEGER
        )
        """
    )
    cursor.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_unique_pending_group_req
        ON server_group_requests(requester_guild_id, primary_guild_id)
        WHERE status = 'pending'
        """
    )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS server_group_blocks (
            primary_guild_id INTEGER NOT NULL
                REFERENCES server_groups(primary_guild_id) ON DELETE CASCADE,
            blocked_guild_id INTEGER NOT NULL,
            blocked_at INTEGER NOT NULL,
            PRIMARY KEY (primary_guild_id, blocked_guild_id),
            CHECK(primary_guild_id != blocked_guild_id)
        )
        """
    )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS server_league_roles (
            guild_id INTEGER NOT NULL,
            league_name TEXT NOT NULL COLLATE NOCASE,
            role_id INTEGER NOT NULL,
            created_by_bot INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY (guild_id, league_name)
        )
        """
    )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS server_local_announce (
            guild_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            PRIMARY KEY (guild_id, channel_id)
        )
        """
    )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS server_decay_log_channels (
            guild_id INTEGER PRIMARY KEY,
            channel_id INTEGER NOT NULL
        )
        """
    )
    conn.commit()


@contextmanager
def server_control_connection(*, immediate: bool = False):
    """Yield (conn, cursor) for server_control.db, creating/migrating safely.

    When ``immediate=True``, starts a ``BEGIN IMMEDIATE`` write transaction
    upfront so concurrent topology checks cannot interleave before acquiring
    a write lock.
    """
    db_path = get_server_control_db_path()
    abs_path = os.path.abspath(db_path)
    parent = os.path.dirname(db_path)
    if parent:
        os.makedirs(parent, exist_ok=True)

    existed_before = os.path.isfile(db_path)
    conn = sqlite3.connect(db_path, isolation_level=None if immediate else "")
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        cursor = conn.cursor()

        with _migrated_control_dbs_lock:
            needs_migration = (not existed_before) or (abs_path not in _migrated_control_dbs)

        if needs_migration:
            _run_migrations(conn, cursor)
            with _migrated_control_dbs_lock:
                _migrated_control_dbs.add(abs_path)

        if immediate:
            conn.execute("BEGIN IMMEDIATE")

        yield conn, cursor
    except BaseException:
        if immediate and conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        if immediate and conn.in_transaction:
            conn.execute("ROLLBACK")
        conn.close()


# ---------------------------------------------------------------------------
# Metadata helpers
# ---------------------------------------------------------------------------

def get_meta(key: str) -> str | None:
    with server_control_connection() as (_conn, cursor):
        cursor.execute("SELECT value FROM server_control_meta WHERE key=?", (key,))
        row = cursor.fetchone()
        return row[0] if row else None


def set_meta(key: str, value: str) -> None:
    with server_control_connection() as (conn, cursor):
        cursor.execute(
            """
            INSERT INTO server_control_meta (key, value)
            VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, value),
        )
        conn.commit()


# ---------------------------------------------------------------------------
# Activation state helpers (/start, /shutdown)
# ---------------------------------------------------------------------------

def get_server_state(guild_id: int) -> dict | None:
    """Return the server_state row for guild_id as a dict, or None if no row exists."""
    gid = int(guild_id)
    with server_control_connection() as (_conn, cursor):
        cursor.execute(
            "SELECT guild_id, is_active, updated_at, updated_by FROM server_state WHERE guild_id=?",
            (gid,),
        )
        row = cursor.fetchone()
    if row is None:
        return None
    return {
        "guild_id": int(row[0]),
        "is_active": bool(row[1]),
        "updated_at": int(row[2]) if row[2] is not None else None,
        "updated_by": int(row[3]) if row[3] is not None else None,
    }


def is_server_active(guild_id: int) -> bool:
    """Return True if guild_id is active; PRIVATE_GUILD_ID is always active."""
    gid = int(guild_id)
    if gid == PRIVATE_GUILD_ID:
        return True
    with server_control_connection() as (_conn, cursor):
        cursor.execute("SELECT is_active FROM server_state WHERE guild_id=?", (gid,))
        row = cursor.fetchone()
        return bool(row and row[0])


def set_server_active(
    guild_id: int,
    active: bool,
    updated_by: int | None = None,
    *,
    now: int | None = None,
) -> None:
    gid = int(guild_id)
    ts = _now_ts(now)
    with server_control_connection() as (conn, cursor):
        cursor.execute(
            """
            INSERT INTO server_state (guild_id, is_active, updated_at, updated_by)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                is_active = excluded.is_active,
                updated_at = excluded.updated_at,
                updated_by = excluded.updated_by
            """,
            (gid, 1 if active else 0, ts, updated_by),
        )
        conn.commit()


def ensure_server_state_row(
    guild_id: int,
    default_active: bool = False,
    *,
    now: int | None = None,
) -> bool:
    """Insert a server_state row if absent without overwriting existing rows."""
    gid = int(guild_id)
    ts = _now_ts(now)
    with server_control_connection() as (conn, cursor):
        cursor.execute(
            """
            INSERT OR IGNORE INTO server_state (guild_id, is_active, updated_at, updated_by)
            VALUES (?, ?, ?, NULL)
            """,
            (gid, 1 if default_active else 0, ts),
        )
        inserted = cursor.rowcount > 0
        conn.commit()
        return inserted


def seed_existing_servers_active_once(
    existing_guild_ids: Iterable[int],
    *,
    now: int | None = None,
) -> int:
    """One-time migration that marks already-existing Elo DB servers active.

    Guarded by `server_control_meta['initial_seed_done'] = '1'` so subsequent
    bot restarts never reactivate newly joined servers. Never overwrites
    explicit `is_active = 0` rows.
    """
    ts = _now_ts(now)
    inserted = 0
    with server_control_connection(immediate=True) as (conn, cursor):
        cursor.execute(
            "SELECT value FROM server_control_meta WHERE key='initial_seed_done'"
        )
        row = cursor.fetchone()
        if row and row[0] == "1":
            return 0

        for raw_gid in existing_guild_ids:
            gid = int(raw_gid)
            cursor.execute(
                """
                INSERT OR IGNORE INTO server_state (guild_id, is_active, updated_at, updated_by)
                VALUES (?, 1, ?, NULL)
                """,
                (gid, ts),
            )
            if cursor.rowcount > 0:
                inserted += 1

        cursor.execute(
            """
            INSERT INTO server_control_meta (key, value)
            VALUES ('initial_seed_done', '1')
            ON CONFLICT(key) DO UPDATE SET value = '1'
            """
        )
        conn.commit()
    return inserted


# ---------------------------------------------------------------------------
# Server group & canonical resolution helpers
# ---------------------------------------------------------------------------

def _group_row_to_dict(row) -> dict | None:
    if not row:
        return None
    return {
        "primary_guild_id": int(row[0]),
        "group_name": str(row[1]),
        "request_channel_id": int(row[2]),
        "created_at": int(row[3]),
    }


def resolve_canonical_guild_id(guild_id: int) -> int:
    """Return Primary guild ID if guild_id is a linked secondary, else guild_id."""
    gid = int(guild_id)
    if gid == PRIVATE_GUILD_ID:
        return gid
    with server_control_connection() as (_conn, cursor):
        cursor.execute(
            "SELECT primary_guild_id FROM server_group_members WHERE linked_guild_id=?",
            (gid,),
        )
        row = cursor.fetchone()
        return int(row[0]) if row else gid


def is_linked_secondary(guild_id: int) -> bool:
    gid = int(guild_id)
    if gid == PRIVATE_GUILD_ID:
        return False
    with server_control_connection() as (_conn, cursor):
        cursor.execute(
            "SELECT 1 FROM server_group_members WHERE linked_guild_id=?",
            (gid,),
        )
        return cursor.fetchone() is not None


def is_group_primary(guild_id: int) -> bool:
    gid = int(guild_id)
    with server_control_connection() as (_conn, cursor):
        cursor.execute(
            "SELECT 1 FROM server_groups WHERE primary_guild_id=?",
            (gid,),
        )
        return cursor.fetchone() is not None


def get_group_by_name(name: str) -> dict | None:
    cleaned = name.strip()
    if not cleaned:
        return None
    with server_control_connection() as (_conn, cursor):
        cursor.execute(
            """
            SELECT primary_guild_id, group_name, request_channel_id, created_at
            FROM server_groups
            WHERE group_name = ? COLLATE NOCASE
            """,
            (cleaned,),
        )
        return _group_row_to_dict(cursor.fetchone())


def get_group_by_primary(primary_id: int) -> dict | None:
    with server_control_connection() as (_conn, cursor):
        cursor.execute(
            """
            SELECT primary_guild_id, group_name, request_channel_id, created_at
            FROM server_groups
            WHERE primary_guild_id = ?
            """,
            (int(primary_id),),
        )
        return _group_row_to_dict(cursor.fetchone())


def get_group_for_guild(guild_id: int) -> dict | None:
    gid = int(guild_id)
    with server_control_connection() as (_conn, cursor):
        cursor.execute(
            "SELECT primary_guild_id FROM server_group_members WHERE linked_guild_id=?",
            (gid,),
        )
        row = cursor.fetchone()
        canonical = int(row[0]) if row else gid
        cursor.execute(
            """
            SELECT primary_guild_id, group_name, request_channel_id, created_at
            FROM server_groups
            WHERE primary_guild_id = ?
            """,
            (canonical,),
        )
        return _group_row_to_dict(cursor.fetchone())


def get_linked_guild_ids(primary_id: int) -> list[int]:
    with server_control_connection() as (_conn, cursor):
        cursor.execute(
            """
            SELECT linked_guild_id
            FROM server_group_members
            WHERE primary_guild_id = ?
            ORDER BY joined_at ASC, linked_guild_id ASC
            """,
            (int(primary_id),),
        )
        return [int(r[0]) for r in cursor.fetchall()]


def get_group_guild_ids(guild_id: int) -> list[int]:
    """Return [primary_id, *linked_ids], or [guild_id] if standalone."""
    gid = int(guild_id)
    with server_control_connection() as (_conn, cursor):
        cursor.execute(
            "SELECT primary_guild_id FROM server_group_members WHERE linked_guild_id=?",
            (gid,),
        )
        row = cursor.fetchone()
        canonical = int(row[0]) if row else gid
        cursor.execute(
            "SELECT 1 FROM server_groups WHERE primary_guild_id=?",
            (canonical,),
        )
        if cursor.fetchone() is None:
            return [gid]
        cursor.execute(
            """
            SELECT linked_guild_id
            FROM server_group_members
            WHERE primary_guild_id = ?
            ORDER BY joined_at ASC, linked_guild_id ASC
            """,
            (canonical,),
        )
        return [canonical, *[int(r[0]) for r in cursor.fetchall()]]


def create_group(
    primary_guild_id: int,
    group_name: str,
    request_channel_id: int,
    *,
    now: int | None = None,
) -> dict:
    gid = int(primary_guild_id)
    name = group_name.strip()
    if not name:
        raise ValueError("Group name cannot be empty.")

    ts = _now_ts(now)
    with server_control_connection(immediate=True) as (conn, cursor):
        cursor.execute(
            "SELECT 1 FROM server_group_members WHERE linked_guild_id=?", (gid,)
        )
        if cursor.fetchone() is not None:
            raise ValueError("A linked secondary server cannot create a group.")

        cursor.execute(
            "SELECT 1 FROM server_groups WHERE primary_guild_id=?", (gid,)
        )
        if cursor.fetchone() is not None:
            raise ValueError("This server is already a group primary.")

        try:
            cursor.execute(
                """
                INSERT INTO server_groups (primary_guild_id, group_name, request_channel_id, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (gid, name, int(request_channel_id), ts),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"Group name '{name}' is already in use.") from exc

        # Cancel any outgoing pending join requests this server had sent to
        # other groups so a stale approval can never hijack it after a future disband.
        cursor.execute(
            """
            SELECT id, requester_guild_id, primary_guild_id, requester_user_id,
                   channel_id, message_id, status, created_at, expires_at,
                   handled_by, handled_at
            FROM server_group_requests
            WHERE requester_guild_id=? AND status='pending'
            """,
            (gid,),
        )
        canceled_outgoing = [_request_row_to_dict(r) for r in cursor.fetchall()]
        if canceled_outgoing:
            cursor.execute(
                """
                UPDATE server_group_requests
                SET status='canceled', handled_at=?
                WHERE requester_guild_id=? AND status='pending'
                """,
                (ts, gid),
            )
            for r in canceled_outgoing:
                r["status"] = "canceled"
                r["handled_at"] = ts

        conn.commit()
    return {
        "primary_guild_id": gid,
        "group_name": name,
        "request_channel_id": int(request_channel_id),
        "created_at": ts,
        "canceled_outgoing_requests": canceled_outgoing,
    }


def update_group_request_channel(primary_guild_id: int, request_channel_id: int) -> bool:
    with server_control_connection() as (conn, cursor):
        cursor.execute(
            "UPDATE server_groups SET request_channel_id=? WHERE primary_guild_id=?",
            (int(request_channel_id), int(primary_guild_id)),
        )
        updated = cursor.rowcount > 0
        conn.commit()
        return updated


def link_guild_to_group(
    linked_guild_id: int,
    primary_guild_id: int,
    *,
    now: int | None = None,
) -> None:
    """Link linked_guild_id under primary_guild_id, enforcing star-topology invariants."""
    lid = int(linked_guild_id)
    pid = int(primary_guild_id)
    if lid == PRIVATE_GUILD_ID:
        raise ValueError("The Mother/management server cannot link as a secondary server.")
    if lid == pid:
        raise ValueError("A server cannot link to itself.")

    ts = _now_ts(now)
    with server_control_connection(immediate=True) as (conn, cursor):
        # Target must be an existing Primary and not itself a linked secondary
        cursor.execute("SELECT 1 FROM server_groups WHERE primary_guild_id=?", (pid,))
        if cursor.fetchone() is None:
            raise ValueError("Target server is not a registered group primary.")

        cursor.execute("SELECT 1 FROM server_group_members WHERE linked_guild_id=?", (pid,))
        if cursor.fetchone() is not None:
            raise ValueError("Target primary server is itself a linked secondary.")

        # Requester cannot be a Primary (even with 0 linked members)
        cursor.execute("SELECT 1 FROM server_groups WHERE primary_guild_id=?", (lid,))
        if cursor.fetchone() is not None:
            raise ValueError(
                "A server that owns a group cannot join another group. Disband its group first."
            )

        # Requester cannot already be linked
        cursor.execute("SELECT 1 FROM server_group_members WHERE linked_guild_id=?", (lid,))
        if cursor.fetchone() is not None:
            raise ValueError("This server is already linked to a group.")

        cursor.execute(
            """
            INSERT INTO server_group_members (linked_guild_id, primary_guild_id, joined_at)
            VALUES (?, ?, ?)
            """,
            (lid, pid, ts),
        )
        conn.commit()


def unlink_guild_from_group(linked_guild_id: int) -> int | None:
    """Remove linked_guild_id from its group. Returns previous primary_guild_id or None."""
    lid = int(linked_guild_id)
    with server_control_connection(immediate=True) as (conn, cursor):
        cursor.execute(
            "SELECT primary_guild_id FROM server_group_members WHERE linked_guild_id=?",
            (lid,),
        )
        row = cursor.fetchone()
        if not row:
            return None
        pid = int(row[0])
        cursor.execute(
            "DELETE FROM server_group_members WHERE linked_guild_id=?",
            (lid,),
        )
        conn.commit()
        return pid


def disband_group(
    primary_guild_id: int,
    *,
    now: int | None = None,
    handled_by: int | None = None,
) -> tuple[list[int], list[dict]]:
    """Disband a Primary's group.

    Returns (previously_linked_guild_ids, canceled_pending_requests).
    Deletes the group (cascading members and blocks) and cancels any pending
    join requests targeting this Primary.
    """
    pid = int(primary_guild_id)
    ts = _now_ts(now)
    with server_control_connection(immediate=True) as (conn, cursor):
        cursor.execute(
            "SELECT linked_guild_id FROM server_group_members WHERE primary_guild_id=? ORDER BY joined_at ASC",
            (pid,),
        )
        linked_ids = [int(r[0]) for r in cursor.fetchall()]

        cursor.execute(
            """
            SELECT id, requester_guild_id, primary_guild_id, requester_user_id,
                   channel_id, message_id, status, created_at, expires_at,
                   handled_by, handled_at
            FROM server_group_requests
            WHERE primary_guild_id=? AND status='pending'
            """,
            (pid,),
        )
        canceled_reqs = [_request_row_to_dict(r) for r in cursor.fetchall()]

        cursor.execute(
            """
            UPDATE server_group_requests
            SET status='canceled', handled_by=?, handled_at=?
            WHERE primary_guild_id=? AND status='pending'
            """,
            (handled_by, ts, pid),
        )
        for r in canceled_reqs:
            r["status"] = "canceled"
            r["handled_by"] = handled_by
            r["handled_at"] = ts
        cursor.execute("DELETE FROM server_groups WHERE primary_guild_id=?", (pid,))
        conn.commit()
    return linked_ids, canceled_reqs


# ---------------------------------------------------------------------------
# Join requests helpers
# ---------------------------------------------------------------------------

def _request_row_to_dict(row) -> dict | None:
    if not row:
        return None
    return {
        "id": int(row[0]),
        "requester_guild_id": int(row[1]),
        "primary_guild_id": int(row[2]),
        "requester_user_id": int(row[3]),
        "channel_id": int(row[4]) if row[4] is not None else None,
        "message_id": int(row[5]) if row[5] is not None else None,
        "status": str(row[6]),
        "created_at": int(row[7]),
        "expires_at": int(row[8]),
        "handled_by": int(row[9]) if row[9] is not None else None,
        "handled_at": int(row[10]) if row[10] is not None else None,
    }


def create_group_request(
    requester_guild_id: int,
    primary_guild_id: int,
    requester_user_id: int,
    *,
    ttl_seconds: int = REQUEST_TTL_SECONDS,
    now: int | None = None,
) -> dict:
    req_gid = int(requester_guild_id)
    pri_gid = int(primary_guild_id)
    if req_gid == PRIVATE_GUILD_ID:
        raise ValueError("The Mother/management server cannot link as a secondary server.")
    if req_gid == pri_gid:
        raise ValueError("A server cannot request to join itself.")

    ts = _now_ts(now)
    expires_at = ts + int(ttl_seconds)

    with server_control_connection(immediate=True) as (conn, cursor):
        # Enforce star-topology, group existence, and blocklist invariants atomically
        cursor.execute("SELECT 1 FROM server_groups WHERE primary_guild_id=?", (pri_gid,))
        if cursor.fetchone() is None:
            raise ValueError("Target server is not a registered group primary.")

        cursor.execute("SELECT 1 FROM server_group_members WHERE linked_guild_id=?", (pri_gid,))
        if cursor.fetchone() is not None:
            raise ValueError("Target primary server is itself a linked secondary.")

        cursor.execute("SELECT 1 FROM server_groups WHERE primary_guild_id=?", (req_gid,))
        if cursor.fetchone() is not None:
            raise ValueError(
                "A server that owns a group cannot join another group. Disband its group first."
            )

        cursor.execute("SELECT 1 FROM server_group_members WHERE linked_guild_id=?", (req_gid,))
        if cursor.fetchone() is not None:
            raise ValueError("This server is already linked to a group.")

        cursor.execute(
            "SELECT 1 FROM server_group_blocks WHERE primary_guild_id=? AND blocked_guild_id=?",
            (pri_gid, req_gid),
        )
        if cursor.fetchone() is not None:
            raise ValueError("This server is blocked from requesting to join this group.")

        # Expire any already-stale pending request for this pair before inserting
        cursor.execute(
            """
            UPDATE server_group_requests
            SET status='expired', handled_at=?
            WHERE requester_guild_id=? AND primary_guild_id=?
              AND status='pending' AND expires_at <= ?
            """,
            (ts, req_gid, pri_gid, ts),
        )
        try:
            cursor.execute(
                """
                INSERT INTO server_group_requests (
                    requester_guild_id, primary_guild_id, requester_user_id,
                    channel_id, message_id, status, created_at, expires_at
                )
                VALUES (?, ?, ?, NULL, NULL, 'pending', ?, ?)
                """,
                (req_gid, pri_gid, int(requester_user_id), ts, expires_at),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError(
                "A pending join request already exists for this server and group."
            ) from exc
        req_id = int(cursor.lastrowid)
        conn.commit()
    return {
        "id": req_id,
        "requester_guild_id": req_gid,
        "primary_guild_id": pri_gid,
        "requester_user_id": int(requester_user_id),
        "channel_id": None,
        "message_id": None,
        "status": "pending",
        "created_at": ts,
        "expires_at": expires_at,
        "handled_by": None,
        "handled_at": None,
    }


def set_group_request_message(request_id: int, channel_id: int, message_id: int) -> None:
    with server_control_connection() as (conn, cursor):
        cursor.execute(
            "UPDATE server_group_requests SET channel_id=?, message_id=? WHERE id=?",
            (int(channel_id), int(message_id), int(request_id)),
        )
        conn.commit()


def get_group_request(request_id: int) -> dict | None:
    with server_control_connection() as (_conn, cursor):
        cursor.execute(
            """
            SELECT id, requester_guild_id, primary_guild_id, requester_user_id,
                   channel_id, message_id, status, created_at, expires_at,
                   handled_by, handled_at
            FROM server_group_requests
            WHERE id=?
            """,
            (int(request_id),),
        )
        return _request_row_to_dict(cursor.fetchone())


def get_pending_request_for_pair(
    requester_guild_id: int,
    primary_guild_id: int,
    *,
    now: int | None = None,
) -> dict | None:
    ts = _now_ts(now)
    with server_control_connection() as (_conn, cursor):
        cursor.execute(
            """
            SELECT id, requester_guild_id, primary_guild_id, requester_user_id,
                   channel_id, message_id, status, created_at, expires_at,
                   handled_by, handled_at
            FROM server_group_requests
            WHERE requester_guild_id=? AND primary_guild_id=?
              AND status='pending' AND expires_at > ?
            """,
            (int(requester_guild_id), int(primary_guild_id), ts),
        )
        return _request_row_to_dict(cursor.fetchone())


def list_pending_requests_for_primary(
    primary_guild_id: int,
    *,
    now: int | None = None,
) -> list[dict]:
    ts = _now_ts(now)
    with server_control_connection() as (_conn, cursor):
        cursor.execute(
            """
            SELECT id, requester_guild_id, primary_guild_id, requester_user_id,
                   channel_id, message_id, status, created_at, expires_at,
                   handled_by, handled_at
            FROM server_group_requests
            WHERE primary_guild_id=? AND status='pending' AND expires_at > ?
            ORDER BY id ASC
            """,
            (int(primary_guild_id), ts),
        )
        return [_request_row_to_dict(r) for r in cursor.fetchall()]


def transition_group_request(
    request_id: int,
    new_status: str,
    *,
    expected_status: str = "pending",
    require_unexpired: bool = True,
    now: int | None = None,
    handled_by: int | None = None,
) -> dict | None:
    """Atomically transition a request's status.

    Returns the updated request dict if this call won the transition
    (`rowcount == 1`), or None if the request did not exist, was already
    transitioned, or had expired.
    """
    ts = _now_ts(now)
    with server_control_connection(immediate=True) as (conn, cursor):
        if require_unexpired:
            cursor.execute(
                """
                UPDATE server_group_requests
                SET status=?, handled_by=?, handled_at=?
                WHERE id=? AND status=? AND expires_at > ?
                """,
                (new_status, handled_by, ts, int(request_id), expected_status, ts),
            )
        else:
            cursor.execute(
                """
                UPDATE server_group_requests
                SET status=?, handled_by=?, handled_at=?
                WHERE id=? AND status=?
                """,
                (new_status, handled_by, ts, int(request_id), expected_status),
            )
        if cursor.rowcount != 1:
            conn.commit()
            return None
        cursor.execute(
            """
            SELECT id, requester_guild_id, primary_guild_id, requester_user_id,
                   channel_id, message_id, status, created_at, expires_at,
                   handled_by, handled_at
            FROM server_group_requests
            WHERE id=?
            """,
            (int(request_id),),
        )
        updated = _request_row_to_dict(cursor.fetchone())
        conn.commit()
        return updated


def approve_and_link_group_request(
    request_id: int,
    *,
    now: int | None = None,
    handled_by: int | None = None,
) -> tuple[dict | None, str | None]:
    """Atomically approve a pending join request and link the server in one transaction.

    Also cancels any other pending join requests submitted by the same
    requester to other Primaries (returned under ``updated["canceled_other_requests"]``)
    so stale approval buttons on other Primaries cannot later hijack the server.

    Returns ``(updated_request, None)`` on success. On failure rolls back the
    entire transaction so the request is never left stuck in ``approved`` while
    unlinked, returning ``(None, error_reason)``.
    """
    ts = _now_ts(now)
    with server_control_connection(immediate=True) as (conn, cursor):
        cursor.execute(
            """
            SELECT id, requester_guild_id, primary_guild_id, requester_user_id,
                   channel_id, message_id, status, created_at, expires_at,
                   handled_by, handled_at
            FROM server_group_requests
            WHERE id=?
            """,
            (int(request_id),),
        )
        row = cursor.fetchone()
        if not row:
            conn.rollback()
            return None, "Request not found."

        req = _request_row_to_dict(row)
        if req["status"] != "pending" or req["expires_at"] <= ts:
            conn.rollback()
            return None, "Request is no longer pending."

        lid = req["requester_guild_id"]
        pid = req["primary_guild_id"]
        if lid == PRIVATE_GUILD_ID:
            conn.rollback()
            return None, "The Mother/management server cannot link as a secondary server."
        if lid == pid:
            conn.rollback()
            return None, "A server cannot link to itself."

        # Validate star-topology invariants before committing any write
        cursor.execute("SELECT 1 FROM server_groups WHERE primary_guild_id=?", (pid,))
        if cursor.fetchone() is None:
            conn.rollback()
            return None, "Target server is not a registered group primary."

        cursor.execute("SELECT 1 FROM server_group_members WHERE linked_guild_id=?", (pid,))
        if cursor.fetchone() is not None:
            conn.rollback()
            return None, "Target primary server is itself a linked secondary."

        cursor.execute("SELECT 1 FROM server_groups WHERE primary_guild_id=?", (lid,))
        if cursor.fetchone() is not None:
            conn.rollback()
            return (
                None,
                "A server that owns a group cannot join another group. Disband its group first.",
            )

        cursor.execute("SELECT 1 FROM server_group_members WHERE linked_guild_id=?", (lid,))
        if cursor.fetchone() is not None:
            conn.rollback()
            return None, "This server is already linked to a group."

        cursor.execute(
            """
            UPDATE server_group_requests
            SET status='approved', handled_by=?, handled_at=?
            WHERE id=? AND status='pending' AND expires_at > ?
            """,
            (handled_by, ts, int(request_id), ts),
        )
        if cursor.rowcount != 1:
            conn.rollback()
            return None, "Request is no longer pending."

        try:
            cursor.execute(
                """
                INSERT INTO server_group_members (linked_guild_id, primary_guild_id, joined_at)
                VALUES (?, ?, ?)
                """,
                (lid, pid, ts),
            )
        except sqlite3.IntegrityError as exc:
            conn.rollback()
            return None, f"Failed to link server: {exc}"

        # Cancel all other pending join requests from this requester to other Primaries
        cursor.execute(
            """
            SELECT id, requester_guild_id, primary_guild_id, requester_user_id,
                   channel_id, message_id, status, created_at, expires_at,
                   handled_by, handled_at
            FROM server_group_requests
            WHERE requester_guild_id=? AND id != ? AND status='pending'
            ORDER BY id ASC
            """,
            (lid, int(request_id)),
        )
        canceled_others = [_request_row_to_dict(r) for r in cursor.fetchall()]
        if canceled_others:
            cursor.execute(
                """
                UPDATE server_group_requests
                SET status='canceled', handled_by=?, handled_at=?
                WHERE requester_guild_id=? AND id != ? AND status='pending'
                """,
                (handled_by, ts, lid, int(request_id)),
            )
            for other in canceled_others:
                other["status"] = "canceled"
                other["handled_by"] = handled_by
                other["handled_at"] = ts

        cursor.execute(
            """
            SELECT id, requester_guild_id, primary_guild_id, requester_user_id,
                   channel_id, message_id, status, created_at, expires_at,
                   handled_by, handled_at
            FROM server_group_requests
            WHERE id=?
            """,
            (int(request_id),),
        )
        updated = _request_row_to_dict(cursor.fetchone())
        updated["canceled_other_requests"] = canceled_others
        conn.commit()
        return updated, None


def expire_stale_requests(*, now: int | None = None) -> list[dict]:
    """Mark all expired pending requests as 'expired' and return them."""
    ts = _now_ts(now)
    with server_control_connection(immediate=True) as (conn, cursor):
        cursor.execute(
            """
            SELECT id, requester_guild_id, primary_guild_id, requester_user_id,
                   channel_id, message_id, status, created_at, expires_at,
                   handled_by, handled_at
            FROM server_group_requests
            WHERE status='pending' AND expires_at <= ?
            ORDER BY id ASC
            """,
            (ts,),
        )
        rows = [_request_row_to_dict(r) for r in cursor.fetchall()]
        if rows:
            cursor.execute(
                """
                UPDATE server_group_requests
                SET status='expired', handled_at=?
                WHERE status='pending' AND expires_at <= ?
                """,
                (ts, ts),
            )
            conn.commit()
            for r in rows:
                r["status"] = "expired"
                r["handled_at"] = ts
        return rows


def cancel_pending_requests_for_guild(
    guild_id: int,
    *,
    now: int | None = None,
) -> list[dict]:
    """Cancel all pending requests submitted by guild_id (e.g. on guild remove)."""
    gid = int(guild_id)
    ts = _now_ts(now)
    with server_control_connection(immediate=True) as (conn, cursor):
        cursor.execute(
            """
            SELECT id, requester_guild_id, primary_guild_id, requester_user_id,
                   channel_id, message_id, status, created_at, expires_at,
                   handled_by, handled_at
            FROM server_group_requests
            WHERE requester_guild_id=? AND status='pending'
            """,
            (gid,),
        )
        rows = [_request_row_to_dict(r) for r in cursor.fetchall()]
        if rows:
            cursor.execute(
                """
                UPDATE server_group_requests
                SET status='canceled', handled_at=?
                WHERE requester_guild_id=? AND status='pending'
                """,
                (ts, gid),
            )
            conn.commit()
            for r in rows:
                r["status"] = "canceled"
                r["handled_at"] = ts
        return rows


# ---------------------------------------------------------------------------
# Blocklist helpers
# ---------------------------------------------------------------------------

def block_guild(
    primary_guild_id: int,
    blocked_guild_id: int,
    *,
    now: int | None = None,
    handled_by: int | None = None,
) -> list[dict]:
    """Add blocked_guild_id to Primary's blocklist and auto-deny any pending request.

    Returns the list of auto-denied/blocked pending requests so the caller can
    disable their approval message buttons.
    """
    pid = int(primary_guild_id)
    bid = int(blocked_guild_id)
    if bid <= 0:
        raise ValueError("Invalid server ID.")
    if pid == bid:
        raise ValueError("A server cannot block itself.")

    ts = _now_ts(now)
    with server_control_connection(immediate=True) as (conn, cursor):
        cursor.execute(
            "SELECT 1 FROM server_groups WHERE primary_guild_id=?",
            (pid,),
        )
        if cursor.fetchone() is None:
            raise ValueError("This server is not a registered group primary.")

        cursor.execute(
            "SELECT 1 FROM server_group_members WHERE primary_guild_id=? AND linked_guild_id=?",
            (pid, bid),
        )
        if cursor.fetchone() is not None:
            raise ValueError(
                "Cannot block a currently linked server. Kick it first with `-group_kick`."
            )

        cursor.execute(
            """
            INSERT INTO server_group_blocks (primary_guild_id, blocked_guild_id, blocked_at)
            VALUES (?, ?, ?)
            ON CONFLICT(primary_guild_id, blocked_guild_id) DO UPDATE SET blocked_at = excluded.blocked_at
            """,
            (pid, bid, ts),
        )
        cursor.execute(
            """
            SELECT id, requester_guild_id, primary_guild_id, requester_user_id,
                   channel_id, message_id, status, created_at, expires_at,
                   handled_by, handled_at
            FROM server_group_requests
            WHERE primary_guild_id=? AND requester_guild_id=? AND status='pending'
            """,
            (pid, bid),
        )
        pending = [_request_row_to_dict(r) for r in cursor.fetchall()]
        if pending:
            cursor.execute(
                """
                UPDATE server_group_requests
                SET status='blocked', handled_by=?, handled_at=?
                WHERE primary_guild_id=? AND requester_guild_id=? AND status='pending'
                """,
                (handled_by, ts, pid, bid),
            )
            for r in pending:
                r["status"] = "blocked"
                r["handled_by"] = handled_by
                r["handled_at"] = ts
        conn.commit()
    return pending


def deny_and_block_group_request(
    request_id: int,
    *,
    now: int | None = None,
    handled_by: int | None = None,
) -> tuple[dict | None, str]:
    """Atomically transition a pending join request to 'blocked' and add its
    requester to Primary's blocklist inside a single IMMEDIATE transaction.

    Returns ``(updated_request_dict, "")`` on success or ``(None, reason)`` if
    the request was already handled, expired, or the group no longer exists.
    """
    rid = int(request_id)
    ts = _now_ts(now)
    with server_control_connection(immediate=True) as (conn, cursor):
        cursor.execute(
            """
            SELECT id, requester_guild_id, primary_guild_id, requester_user_id,
                   channel_id, message_id, status, created_at, expires_at,
                   handled_by, handled_at
            FROM server_group_requests
            WHERE id=?
            """,
            (rid,),
        )
        row = _request_row_to_dict(cursor.fetchone())
        if row is None:
            conn.rollback()
            return None, "Join request not found."
        if row["status"] != "pending":
            conn.rollback()
            return None, f"Join request was already handled ({row['status']})."
        if row["expires_at"] <= ts:
            cursor.execute(
                """
                UPDATE server_group_requests
                SET status='expired', handled_at=?
                WHERE id=? AND status='pending'
                """,
                (ts, rid),
            )
            conn.commit()
            return None, "Join request has expired."

        pid = row["primary_guild_id"]
        bid = row["requester_guild_id"]
        if pid == bid:
            conn.rollback()
            return None, "A server cannot block itself."

        cursor.execute(
            "SELECT 1 FROM server_groups WHERE primary_guild_id=?",
            (pid,),
        )
        if cursor.fetchone() is None:
            conn.rollback()
            return None, "The target server group no longer exists."

        cursor.execute(
            "SELECT 1 FROM server_group_members WHERE primary_guild_id=? AND linked_guild_id=?",
            (pid, bid),
        )
        if cursor.fetchone() is not None:
            conn.rollback()
            return None, "The requesting server is already linked to this group."

        cursor.execute(
            """
            UPDATE server_group_requests
            SET status='blocked', handled_by=?, handled_at=?
            WHERE id=? AND status='pending' AND expires_at > ?
            """,
            (handled_by, ts, rid, ts),
        )
        if cursor.rowcount != 1:
            conn.rollback()
            return None, "Join request could not be transitioned."

        cursor.execute(
            """
            INSERT INTO server_group_blocks (primary_guild_id, blocked_guild_id, blocked_at)
            VALUES (?, ?, ?)
            ON CONFLICT(primary_guild_id, blocked_guild_id) DO UPDATE SET blocked_at = excluded.blocked_at
            """,
            (pid, bid, ts),
        )
        conn.commit()

    row["status"] = "blocked"
    row["handled_by"] = handled_by
    row["handled_at"] = ts
    return row, ""


def unblock_guild(primary_guild_id: int, blocked_guild_id: int) -> bool:
    with server_control_connection() as (conn, cursor):
        cursor.execute(
            "DELETE FROM server_group_blocks WHERE primary_guild_id=? AND blocked_guild_id=?",
            (int(primary_guild_id), int(blocked_guild_id)),
        )
        removed = cursor.rowcount > 0
        conn.commit()
        return removed


def is_guild_blocked(primary_guild_id: int, blocked_guild_id: int) -> bool:
    with server_control_connection() as (_conn, cursor):
        cursor.execute(
            "SELECT 1 FROM server_group_blocks WHERE primary_guild_id=? AND blocked_guild_id=?",
            (int(primary_guild_id), int(blocked_guild_id)),
        )
        return cursor.fetchone() is not None


def list_blocked_guilds(primary_guild_id: int) -> list[tuple[int, int]]:
    """Return list of (blocked_guild_id, blocked_at) sorted newest first."""
    with server_control_connection() as (_conn, cursor):
        cursor.execute(
            """
            SELECT blocked_guild_id, blocked_at
            FROM server_group_blocks
            WHERE primary_guild_id=?
            ORDER BY blocked_at DESC, blocked_guild_id ASC
            """,
            (int(primary_guild_id),),
        )
        return [(int(r[0]), int(r[1])) for r in cursor.fetchall()]


# ---------------------------------------------------------------------------
# Per-server league role mapping helpers
# ---------------------------------------------------------------------------

def get_server_league_roles(guild_id: int) -> list[dict]:
    with server_control_connection() as (_conn, cursor):
        cursor.execute(
            """
            SELECT league_name, role_id, created_by_bot
            FROM server_league_roles
            WHERE guild_id=?
            ORDER BY league_name COLLATE NOCASE ASC
            """,
            (int(guild_id),),
        )
        return [
            {
                "league_name": str(r[0]),
                "role_id": int(r[1]),
                "created_by_bot": bool(r[2]),
            }
            for r in cursor.fetchall()
        ]


def get_server_league_role_id(guild_id: int, league_name: str) -> int | None:
    with server_control_connection() as (_conn, cursor):
        cursor.execute(
            """
            SELECT role_id
            FROM server_league_roles
            WHERE guild_id=? AND league_name=? COLLATE NOCASE
            """,
            (int(guild_id), league_name),
        )
        row = cursor.fetchone()
        return int(row[0]) if row else None


def upsert_server_league_role(
    guild_id: int,
    league_name: str,
    role_id: int,
    created_by_bot: bool = True,
) -> None:
    with server_control_connection() as (conn, cursor):
        cursor.execute(
            """
            INSERT INTO server_league_roles (guild_id, league_name, role_id, created_by_bot)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(guild_id, league_name) DO UPDATE SET
                role_id = excluded.role_id,
                created_by_bot = excluded.created_by_bot
            """,
            (int(guild_id), league_name, int(role_id), 1 if created_by_bot else 0),
        )
        conn.commit()


def delete_server_league_role(guild_id: int, league_name: str) -> bool:
    with server_control_connection() as (conn, cursor):
        cursor.execute(
            "DELETE FROM server_league_roles WHERE guild_id=? AND league_name=? COLLATE NOCASE",
            (int(guild_id), league_name),
        )
        deleted = cursor.rowcount > 0
        conn.commit()
        return deleted


def clear_server_league_roles(guild_id: int) -> int:
    with server_control_connection() as (conn, cursor):
        cursor.execute(
            "DELETE FROM server_league_roles WHERE guild_id=?",
            (int(guild_id),),
        )
        deleted = cursor.rowcount
        conn.commit()
        return deleted


# ---------------------------------------------------------------------------
# Per-server local league announce channel helpers
# ---------------------------------------------------------------------------

def get_local_announce_channel_ids(guild_id: int) -> list[int]:
    with server_control_connection() as (_conn, cursor):
        cursor.execute(
            "SELECT channel_id FROM server_local_announce WHERE guild_id=? ORDER BY channel_id ASC",
            (int(guild_id),),
        )
        return [int(r[0]) for r in cursor.fetchall()]


def set_local_announce_channel_ids(guild_id: int, channel_ids: Iterable[int]) -> None:
    gid = int(guild_id)
    unique = sorted({int(cid) for cid in channel_ids})
    with server_control_connection(immediate=True) as (conn, cursor):
        cursor.execute("DELETE FROM server_local_announce WHERE guild_id=?", (gid,))
        if unique:
            cursor.executemany(
                "INSERT INTO server_local_announce (guild_id, channel_id) VALUES (?, ?)",
                [(gid, cid) for cid in unique],
            )
        conn.commit()


def add_local_announce_channel_id(guild_id: int, channel_id: int) -> None:
    with server_control_connection() as (conn, cursor):
        cursor.execute(
            "INSERT OR IGNORE INTO server_local_announce (guild_id, channel_id) VALUES (?, ?)",
            (int(guild_id), int(channel_id)),
        )
        conn.commit()


def remove_local_announce_channel_id(guild_id: int, channel_id: int) -> bool:
    with server_control_connection() as (conn, cursor):
        cursor.execute(
            "DELETE FROM server_local_announce WHERE guild_id=? AND channel_id=?",
            (int(guild_id), int(channel_id)),
        )
        removed = cursor.rowcount > 0
        conn.commit()
        return removed


def clear_local_announce_channels(guild_id: int) -> int:
    with server_control_connection() as (conn, cursor):
        cursor.execute(
            "DELETE FROM server_local_announce WHERE guild_id=?",
            (int(guild_id),),
        )
        deleted = cursor.rowcount
        conn.commit()
        return deleted


# ---------------------------------------------------------------------------
# Per-server monthly decay log channel (-decay_setup)
# ---------------------------------------------------------------------------

def _read_physical_db_decay_log_channel_id(guild_id: int) -> int | None:
    """Read settings.decay_log_channel_id directly from the physical guild's
    own SQLite file (without canonical primary redirection). This preserves
    decay channels configured on a standalone or pre-link secondary server."""
    gid = int(guild_id)
    db_path = _elo_db.find_physical_db_path(gid)
    if not db_path or not os.path.isfile(db_path):
        return None
    conn = sqlite3.connect(db_path)
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT decay_log_channel_id FROM settings WHERE guild_id=?",
            (gid,),
        )
        row = cursor.fetchone()
        return int(row[0]) if row and row[0] is not None else None
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _clear_physical_db_decay_log_channel_id(guild_id: int) -> None:
    """Clear settings.decay_log_channel_id in the physical guild's own DB
    file if it exists, so a cleared channel is not resurrected by fallback."""
    gid = int(guild_id)
    db_path = _elo_db.find_physical_db_path(gid)
    if not db_path or not os.path.isfile(db_path):
        return
    conn = sqlite3.connect(db_path)
    try:
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE settings SET decay_log_channel_id = NULL WHERE guild_id=?",
            (gid,),
        )
        conn.commit()
    except sqlite3.Error:
        pass
    finally:
        conn.close()


def get_local_decay_log_channel_info(guild_id: int) -> tuple[int | None, str | None]:
    """Return (channel_id, source) for this physical guild's monthly decay log
    channel, where source is 'server_control', 'physical_db', or None."""
    gid = int(guild_id)
    with server_control_connection() as (_conn, cursor):
        cursor.execute(
            "SELECT channel_id FROM server_decay_log_channels WHERE guild_id=?",
            (gid,),
        )
        row = cursor.fetchone()
    if row is not None and row[0] is not None:
        return int(row[0]), "server_control"
    legacy_cid = _read_physical_db_decay_log_channel_id(gid)
    if legacy_cid is not None:
        return legacy_cid, "physical_db"
    return None, None


def get_local_decay_log_channel_id(guild_id: int) -> int | None:
    """Return the monthly decay log channel configured for this physical
    guild, falling back to its legacy per-guild Elo DB setting if present."""
    cid, _source = get_local_decay_log_channel_info(guild_id)
    return cid


def set_local_decay_log_channel_id(guild_id: int, channel_id: int | None) -> None:
    """Set or clear the monthly decay log channel for this physical guild."""
    gid = int(guild_id)
    with server_control_connection() as (conn, cursor):
        if channel_id is None:
            cursor.execute(
                "DELETE FROM server_decay_log_channels WHERE guild_id=?",
                (gid,),
            )
        else:
            cursor.execute(
                """
                INSERT INTO server_decay_log_channels (guild_id, channel_id)
                VALUES (?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET channel_id = excluded.channel_id
                """,
                (gid, int(channel_id)),
            )
        conn.commit()

    if channel_id is None:
        _clear_physical_db_decay_log_channel_id(gid)
    elif gid == resolve_canonical_guild_id(gid):
        _elo_db.set_decay_log_channel_id(gid, int(channel_id))


def get_group_decay_log_targets(guild_id: int) -> list[tuple[int, int, bool]]:
    """Return (guild_id, channel_id, is_primary) for every active server in
    the guild's group that has a decay log channel configured (primary first,
    then linked secondaries), deduplicated by channel_id."""
    canonical_id = resolve_canonical_guild_id(int(guild_id))
    seen: set[int] = set()
    targets: list[tuple[int, int, bool]] = []
    for gid in get_group_guild_ids(guild_id):
        state = get_server_state(gid)
        if gid != PRIVATE_GUILD_ID and state is not None and not state["is_active"]:
            continue
        cid = get_local_decay_log_channel_id(gid)
        if cid is not None and cid not in seen:
            seen.add(cid)
            targets.append((gid, cid, gid == canonical_id))
    return targets


def get_group_decay_log_channel_ids(guild_id: int) -> list[int]:
    """Return all configured decay log channel IDs across active servers in
    the guild's group (primary first, then linked secondaries), deduplicated."""
    return [cid for _gid, cid, _is_pri in get_group_decay_log_targets(guild_id)]


# ---------------------------------------------------------------------------
# Deferred Primary league-role strip queue (for /shutdown -> /start cleanup)
# ---------------------------------------------------------------------------

def _pending_strip_key(guild_id: int) -> str:
    return f"pending_primary_strip_roles:{int(guild_id)}"


def _parse_role_id_list(raw: str | None) -> list[int]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, list):
            return []
        return sorted({int(x) for x in parsed})
    except (json.JSONDecodeError, TypeError, ValueError):
        return []


def get_pending_primary_strip_roles(guild_id: int) -> list[int]:
    return _parse_role_id_list(get_meta(_pending_strip_key(guild_id)))


def add_pending_primary_strip_roles(guild_id: int, role_ids: Iterable[int]) -> list[int]:
    additions = {int(rid) for rid in role_ids if rid is not None}
    key = _pending_strip_key(guild_id)
    with server_control_connection(immediate=True) as (conn, cursor):
        cursor.execute("SELECT value FROM server_control_meta WHERE key=?", (key,))
        row = cursor.fetchone()
        merged = sorted(set(_parse_role_id_list(row[0] if row else None)) | additions)
        if merged:
            cursor.execute(
                """
                INSERT INTO server_control_meta (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, json.dumps(merged)),
            )
        conn.commit()
    return merged


def remove_pending_primary_strip_roles(guild_id: int, role_ids: Iterable[int]) -> list[int]:
    removals = {int(rid) for rid in role_ids if rid is not None}
    key = _pending_strip_key(guild_id)
    with server_control_connection(immediate=True) as (conn, cursor):
        cursor.execute("SELECT value FROM server_control_meta WHERE key=?", (key,))
        row = cursor.fetchone()
        remaining = sorted(set(_parse_role_id_list(row[0] if row else None)) - removals)
        if remaining:
            cursor.execute(
                """
                INSERT INTO server_control_meta (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, json.dumps(remaining)),
            )
        else:
            cursor.execute("DELETE FROM server_control_meta WHERE key=?", (key,))
        conn.commit()
    return remaining


def clear_pending_primary_strip_roles(guild_id: int) -> None:
    key = _pending_strip_key(guild_id)
    with server_control_connection(immediate=True) as (conn, cursor):
        cursor.execute("DELETE FROM server_control_meta WHERE key=?", (key,))
        conn.commit()
