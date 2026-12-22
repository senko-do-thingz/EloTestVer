"""Unit tests for Task 01: global server_control.db persistence layer."""
from __future__ import annotations

import os
import sqlite3

import pytest

from config import PRIVATE_GUILD_ID
import db.elo_db as elo_db
import db.server_control_db as scdb


@pytest.fixture
def isolated_control_db(tmp_path, monkeypatch):
    monkeypatch.setattr(elo_db, "DB_FOLDER", str(tmp_path))
    monkeypatch.setattr(scdb, "_migrated_control_dbs", set())
    return tmp_path


def test_tables_initialize_cleanly_in_empty_folder(isolated_control_db):
    path = scdb.get_server_control_db_path()
    assert path == os.path.join(str(isolated_control_db), "server_control.db")

    with scdb.server_control_connection() as (_conn, cursor):
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = {row[0] for row in cursor.fetchall()}

    expected = {
        "server_control_meta",
        "server_state",
        "server_groups",
        "server_group_members",
        "server_group_requests",
        "server_group_blocks",
        "server_league_roles",
        "server_local_announce",
    }
    assert expected.issubset(tables)


def test_activation_defaults_private_and_one_time_seed(isolated_control_db):
    assert scdb.is_server_active(PRIVATE_GUILD_ID) is True
    assert scdb.is_server_active(111) is False

    # Explicit shutdown must be preserved by seeding
    scdb.set_server_active(222, False, updated_by=999)
    assert scdb.is_server_active(222) is False

    inserted = scdb.seed_existing_servers_active_once([111, 222, 333])
    assert inserted == 2
    assert scdb.is_server_active(111) is True
    assert scdb.is_server_active(222) is False
    assert scdb.is_server_active(333) is True

    # Subsequent calls are guaranteed no-ops even for newly discovered IDs
    assert scdb.seed_existing_servers_active_once([444, 555]) == 0
    assert scdb.is_server_active(444) is False

    # ensure_server_state_row records explicit shutdown without overwriting active
    assert scdb.ensure_server_state_row(444, default_active=False) is True
    assert scdb.ensure_server_state_row(444, default_active=True) is False
    assert scdb.is_server_active(444) is False
    assert scdb.ensure_server_state_row(111, default_active=False) is False
    assert scdb.is_server_active(111) is True


def test_group_creation_linking_canonical_and_invariants(isolated_control_db):
    grp = scdb.create_group(100, "Alpha League", 9001, now=1000)
    assert grp["primary_guild_id"] == 100
    assert scdb.get_group_by_name("alpha league")["primary_guild_id"] == 100
    assert scdb.is_group_primary(100) is True
    assert scdb.resolve_canonical_guild_id(100) == 100

    # Duplicate name case-insensitive rejected
    with pytest.raises(ValueError):
        scdb.create_group(200, "ALPHA LEAGUE", 9002)

    # Self-linking rejected
    with pytest.raises(ValueError):
        scdb.link_guild_to_group(100, 100)

    # Linking into non-primary rejected
    with pytest.raises(ValueError):
        scdb.link_guild_to_group(200, 999)

    # Normal link works
    scdb.link_guild_to_group(200, 100, now=1010)
    assert scdb.is_linked_secondary(200) is True
    assert scdb.resolve_canonical_guild_id(200) == 100
    assert scdb.get_group_guild_ids(200) == [100, 200]
    assert scdb.get_group_for_guild(200)["group_name"] == "Alpha League"

    # Linked secondary cannot create a group or link to another group
    with pytest.raises(ValueError):
        scdb.create_group(200, "Beta", 9003)

    # Primary with 0 members STILL cannot link into another group
    scdb.create_group(300, "Gamma", 9004, now=1020)
    with pytest.raises(ValueError):
        scdb.link_guild_to_group(300, 100)

    # Cannot link to a linked secondary (no chains)
    with pytest.raises(ValueError):
        scdb.link_guild_to_group(400, 200)

    # Unlink restores standalone
    assert scdb.unlink_guild_from_group(200) == 100
    assert scdb.is_linked_secondary(200) is False
    assert scdb.resolve_canonical_guild_id(200) == 200


def test_requests_atomicity_expiry_blocks_and_disband(isolated_control_db):
    scdb.create_group(100, "Main", 5000, now=1000)

    req = scdb.create_group_request(200, 100, 777, ttl_seconds=3600, now=1000)
    scdb.set_group_request_message(req["id"], 5000, 88888)
    loaded = scdb.get_group_request(req["id"])
    assert loaded["channel_id"] == 5000
    assert loaded["message_id"] == 88888

    # Duplicate pending request blocked by partial unique index
    with pytest.raises(ValueError):
        scdb.create_group_request(200, 100, 777, now=1005)

    # Atomic transition: first wins, second loses
    win = scdb.transition_group_request(req["id"], "approved", now=1500, handled_by=42)
    assert win is not None and win["status"] == "approved" and win["handled_by"] == 42
    lose = scdb.transition_group_request(req["id"], "denied", now=1501, handled_by=43)
    assert lose is None

    # Expired request cannot be approved and is swept cleanly
    req2 = scdb.create_group_request(300, 100, 778, ttl_seconds=60, now=2000)
    assert scdb.transition_group_request(req2["id"], "approved", now=2060) is None
    expired = scdb.expire_stale_requests(now=2060)
    assert [r["id"] for r in expired] == [req2["id"]]

    # Blocking auto-denies/blocks pending request
    req3 = scdb.create_group_request(400, 100, 779, ttl_seconds=3600, now=3000)
    auto_blocked = scdb.block_guild(100, 400, now=3010, handled_by=42)
    assert [r["id"] for r in auto_blocked] == [req3["id"]]
    assert scdb.is_guild_blocked(100, 400) is True
    assert scdb.unblock_guild(100, 400) is True
    assert scdb.is_guild_blocked(100, 400) is False

    # Disband cascades members & blocks and cancels pending requests
    scdb.link_guild_to_group(200, 100, now=3100)
    req4 = scdb.create_group_request(500, 100, 780, ttl_seconds=3600, now=3100)
    scdb.block_guild(100, 600, now=3100)
    linked, canceled = scdb.disband_group(100, now=3200, handled_by=42)
    assert linked == [200]
    assert [r["id"] for r in canceled] == [req4["id"]]
    assert scdb.is_group_primary(100) is False
    assert scdb.is_linked_secondary(200) is False
    assert scdb.list_blocked_guilds(100) == []


def test_league_roles_nocase_and_local_announce(isolated_control_db):
    scdb.upsert_server_league_role(200, "Gold", 1111, created_by_bot=True)
    assert scdb.get_server_league_role_id(200, "gold") == 1111
    scdb.upsert_server_league_role(200, "GOLD", 2222, created_by_bot=False)
    rows = scdb.get_server_league_roles(200)
    assert len(rows) == 1
    assert rows[0]["role_id"] == 2222
    assert rows[0]["created_by_bot"] is False
    assert scdb.delete_server_league_role(200, "gold") is True
    assert scdb.get_server_league_roles(200) == []

    scdb.add_local_announce_channel_id(200, 901)
    scdb.add_local_announce_channel_id(200, 901)
    scdb.add_local_announce_channel_id(200, 902)
    assert scdb.get_local_announce_channel_ids(200) == [901, 902]
    assert scdb.remove_local_announce_channel_id(200, 901) is True
    assert scdb.get_local_announce_channel_ids(200) == [902]


def test_approve_and_link_is_atomic_and_rolls_back_on_invariant_failure(isolated_control_db):
    scdb.create_group(100, "Main", 5000, now=1000)
    scdb.create_group(300, "Other", 5001, now=1000)

    # Requester 200 submits request to Main, then links to Other before Main approves
    req = scdb.create_group_request(200, 100, 777, ttl_seconds=3600, now=1000)
    scdb.link_guild_to_group(200, 300, now=1010)

    # Atomic approve+link must fail AND leave request in 'pending' (never stuck 'approved')
    won, err = scdb.approve_and_link_group_request(req["id"], now=1020, handled_by=42)
    assert won is None
    assert err is not None
    assert scdb.get_group_request(req["id"])["status"] == "pending"
    assert scdb.resolve_canonical_guild_id(200) == 300

    # Once unlinked from Other, approve+link succeeds atomically in one transaction
    scdb.unlink_guild_from_group(200)
    won2, err2 = scdb.approve_and_link_group_request(req["id"], now=1030, handled_by=42)
    assert won2 is not None and err2 is None
    assert won2["status"] == "approved"
    assert scdb.resolve_canonical_guild_id(200) == 100


def test_approve_cancels_pending_requests_to_other_primaries(isolated_control_db):
    scdb.create_group(100, "GroupA", 5000, now=1000)
    scdb.create_group(300, "GroupB", 5001, now=1000)

    req_a = scdb.create_group_request(200, 100, 777, ttl_seconds=3600, now=1000)
    req_b = scdb.create_group_request(200, 300, 777, ttl_seconds=3600, now=1005)
    scdb.set_group_request_message(req_b["id"], 5001, 99999)

    won, err = scdb.approve_and_link_group_request(req_a["id"], now=1010, handled_by=42)
    assert won is not None and err is None
    assert [r["id"] for r in won["canceled_other_requests"]] == [req_b["id"]]
    assert scdb.get_group_request(req_b["id"])["status"] == "canceled"

    # Even if 200 leaves GroupA immediately, Primary B cannot hijack it via stale req_b
    scdb.unlink_guild_from_group(200)
    hijack, hijack_err = scdb.approve_and_link_group_request(req_b["id"], now=1020, handled_by=99)
    assert hijack is None and hijack_err is not None
    assert scdb.is_linked_secondary(200) is False


def test_immediate_connection_rolls_back_uncommitted_writes_on_early_exit(isolated_control_db):
    def _write_without_commit():
        with scdb.server_control_connection(immediate=True) as (_conn, cursor):
            cursor.execute(
                "INSERT INTO server_control_meta (key, value) VALUES ('uncommitted_key', 'yes')"
            )
            return

    _write_without_commit()
    assert scdb.get_meta("uncommitted_key") is None


def test_get_server_state_handles_null_updated_at(isolated_control_db):
    with scdb.server_control_connection() as (conn, cursor):
        cursor.execute(
            "INSERT INTO server_state (guild_id, is_active, updated_at, updated_by) "
            "VALUES (777, 1, NULL, NULL)"
        )
        conn.commit()
    state = scdb.get_server_state(777)
    assert state == {
        "guild_id": 777,
        "is_active": True,
        "updated_at": None,
        "updated_by": None,
    }


def test_round7_mother_server_cannot_link_as_secondary(isolated_control_db):
    """High #1 regression: PRIVATE_GUILD_ID can never be linked or request to join an external group."""
    scdb.create_group(100, "ExternalGroup", 9000)

    with pytest.raises(ValueError, match="Mother"):
        scdb.link_guild_to_group(PRIVATE_GUILD_ID, 100)

    with pytest.raises(ValueError, match="Mother"):
        scdb.create_group_request(PRIVATE_GUILD_ID, 100, 1)

    # Even if a raw DB row were manually forced, defense-in-depth guards hold
    with scdb.server_control_connection(immediate=True) as (conn, cursor):
        cursor.execute(
            "INSERT INTO server_group_members (linked_guild_id, primary_guild_id, joined_at) "
            "VALUES (?, ?, 1)",
            (PRIVATE_GUILD_ID, 100),
        )
        conn.commit()
    assert scdb.resolve_canonical_guild_id(PRIVATE_GUILD_ID) == PRIVATE_GUILD_ID
    assert scdb.is_linked_secondary(PRIVATE_GUILD_ID) is False


def test_round7_pending_primary_strip_roles_helpers(isolated_control_db):
    assert scdb.get_pending_primary_strip_roles(100) == []
    assert scdb.add_pending_primary_strip_roles(100, [502, 501, 502]) == [501, 502]
    assert scdb.remove_pending_primary_strip_roles(100, [501]) == [502]
    scdb.clear_pending_primary_strip_roles(100)
    assert scdb.get_pending_primary_strip_roles(100) == []


def test_round8_create_group_request_enforces_db_invariants_and_exports(isolated_control_db):
    """Medium #4 & Low #8 regressions: create_group_request checks invariants inside BEGIN IMMEDIATE; db/__init__ exports helpers."""
    import db

    # Low #8: public helpers re-exported from db package
    for attr in (
        "get_server_state",
        "get_pending_primary_strip_roles",
        "add_pending_primary_strip_roles",
        "remove_pending_primary_strip_roles",
        "clear_pending_primary_strip_roles",
    ):
        assert hasattr(db, attr)

    # Target group does not exist
    with pytest.raises(ValueError, match="not a registered group primary"):
        scdb.create_group_request(200, 999, 1)

    scdb.create_group(100, "GroupA", 5000, now=1000)
    scdb.create_group(300, "GroupB", 5001, now=1000)

    # Requester is already a Primary (even with 0 linked members)
    with pytest.raises(ValueError, match="owns a group"):
        scdb.create_group_request(300, 100, 1, now=1005)

    # Requester is already linked to a group
    scdb.link_guild_to_group(200, 300, now=1010)
    with pytest.raises(ValueError, match="already linked"):
        scdb.create_group_request(200, 100, 1, now=1015)

    # Requester is blocked by target Primary
    scdb.block_guild(100, 400, now=1020)
    with pytest.raises(ValueError, match="blocked"):
        scdb.create_group_request(400, 100, 1, now=1025)



def test_round9_create_group_cancels_outgoing_and_atomic_deny_block(isolated_control_db):
    """Round 9 DB invariants: create_group cancels outgoing pending requests, block_guild checks invariants, deny_and_block is atomic, disband_group updates returned dicts."""
    scdb.create_group(100, "Alpha", 5000, now=1000)

    # Server 200 sends outgoing join request to Alpha, then creates its own group Beta
    out_req = scdb.create_group_request(200, 100, 10, now=1010)
    beta = scdb.create_group(200, "Beta", 5001, now=1020)
    assert len(beta["canceled_outgoing_requests"]) == 1
    assert beta["canceled_outgoing_requests"][0]["id"] == out_req["id"]
    assert beta["canceled_outgoing_requests"][0]["status"] == "canceled"
    assert scdb.get_group_request(out_req["id"])["status"] == "canceled"

    # disband_group returns canceled_reqs with updated status/handled_by/handled_at
    in_req = scdb.create_group_request(300, 200, 20, now=1030)
    _linked, canceled = scdb.disband_group(200, now=1040, handled_by=99)
    assert len(canceled) == 1
    assert canceled[0]["id"] == in_req["id"]
    assert canceled[0]["status"] == "canceled"
    assert canceled[0]["handled_by"] == 99
    assert canceled[0]["handled_at"] == 1040

    # block_guild raises ValueError (not raw sqlite3.IntegrityError) when primary doesn't exist or target is linked
    with pytest.raises(ValueError, match="not a registered group primary"):
        scdb.block_guild(200, 300, now=1050)

    scdb.link_guild_to_group(300, 100, now=1060)
    with pytest.raises(ValueError, match="currently linked"):
        scdb.block_guild(100, 300, now=1070)

    # Atomic deny_and_block_group_request transitions request AND adds blocklist row in one txn
    req_blk = scdb.create_group_request(400, 100, 40, now=1080)
    won, err = scdb.deny_and_block_group_request(req_blk["id"], now=1090, handled_by=77)
    assert err == ""
    assert won is not None and won["status"] == "blocked"
    assert scdb.is_guild_blocked(100, 400) is True
    assert scdb.get_group_request(req_blk["id"])["status"] == "blocked"

    # Calling again fails cleanly
    won2, err2 = scdb.deny_and_block_group_request(req_blk["id"], now=1095, handled_by=77)
    assert won2 is None and "already handled" in err2
