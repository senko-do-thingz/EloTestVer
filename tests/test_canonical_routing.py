"""Tests for Task 03: canonical guild ID routing, settings normalization, lock/cache/archive sharing, and local announce migration."""
from __future__ import annotations

import json
import os

import pytest

import db.elo_db as elo_db
import db.server_control_db as scdb
from cogs.admin_elo.decay import AdminEloDecayCog
from cogs.reporting import ReportingCog
from utils import lb_archive, lb_cache
from utils.league import (
    add_league_announce_channel_id,
    get_league_announce_channel_ids,
    remove_league_announce_channel_id,
)


@pytest.fixture
def routed_env(tmp_path, monkeypatch):
    monkeypatch.setattr(elo_db, "DB_FOLDER", str(tmp_path))
    monkeypatch.setattr(elo_db, "_migrated_dbs", set())
    monkeypatch.setattr(scdb, "_migrated_control_dbs", set())
    lb_cache.invalidate_all()
    return tmp_path


def test_shared_db_and_settings_resolve_through_canonical_primary(routed_env):
    primary_id, linked_id = 1001, 2002
    scdb.create_group(primary_id, "Alpha", 9000)
    scdb.link_guild_to_group(linked_id, primary_id)

    # Configure Primary settings
    elo_db.set_max_month(primary_id, 4)
    elo_db.set_season_month(primary_id, 7, 3)
    elo_db.set_dev_mode(primary_id, True)
    elo_db.set_nickname(primary_id, "ALP")
    elo_db.set_decay_log_channel_id(primary_id, 5555)

    # Reads from Linked server must see Primary's exact settings (never Season 1 Month 1!)
    assert elo_db.get_db_path(linked_id) == elo_db.get_db_path(primary_id)
    assert elo_db.get_season_month(linked_id) == (7, 3)
    assert elo_db.get_max_month(linked_id) == 4
    assert elo_db.max_month_for_season(linked_id, 7) == 4
    assert elo_db.get_dev_mode(linked_id) is True
    assert elo_db.get_nickname(linked_id) == "ALP"
    assert elo_db.get_decay_log_channel_id(linked_id) == 5555
    assert AdminEloDecayCog._preview_season_month_transition(linked_id) == (7, 3, 7, 4)

    # Cursor-based season/month read (used during match reporting) also resolves canonical
    with elo_db.db_connection(linked_id) as (conn, cursor):
        assert elo_db.get_season_month_cursor(cursor, linked_id) == (7, 3)
        cursor.execute("INSERT INTO players (id, name, elo) VALUES ('10', 'Alice', 550)")
        conn.commit()

    # Player registered via linked server is immediately visible on Primary
    with elo_db.db_connection(primary_id) as (_conn, cursor):
        cursor.execute("SELECT name, elo FROM players WHERE id='10'")
        assert cursor.fetchone() == ("Alice", 550)


def test_discovery_skips_control_counting_and_linked_dbs_preventing_double_decay(routed_env):
    primary_id, linked_id, standalone_id = 1001, 2002, 3003

    # Create Elo DBs for all three BEFORE linking (simulating pre-existing local DB on linked)
    for gid in (primary_id, linked_id, standalone_id):
        with elo_db.db_connection(gid) as (conn, _c):
            conn.commit()

    # Create a counting DB (c_<id>.db) both flat and in an annotated subfolder
    with open(os.path.join(str(routed_env), f"c_{primary_id}.db"), "wb") as f:
        f.write(b"")
    ann_dir = os.path.join(str(routed_env), f"{standalone_id}_Note")
    os.makedirs(ann_dir, exist_ok=True)
    with open(os.path.join(ann_dir, f"c_{standalone_id}.db"), "wb") as f:
        f.write(b"")

    scdb.create_group(primary_id, "Alpha", 9000)
    scdb.link_guild_to_group(linked_id, primary_id)

    db_paths = elo_db.list_all_db_paths()
    basenames = {os.path.basename(p) for p in db_paths}
    assert "server_control.db" not in basenames
    assert f"c_{primary_id}.db" not in basenames
    assert f"c_{standalone_id}.db" not in basenames
    assert f"{linked_id}.db" not in basenames

    # list_all_guild_ids excludes linked_id so AutoDecayCog never double-decays Primary
    assert elo_db.list_all_guild_ids() == [primary_id, standalone_id]


def test_lb_cache_archive_and_pending_report_lock_are_canonical(routed_env, tmp_path, monkeypatch):
    primary_id, linked_id = 1001, 2002
    scdb.create_group(primary_id, "Alpha", 9000)
    scdb.link_guild_to_group(linked_id, primary_id)

    # lb_cache shared across Primary & Linked
    lb_cache.put(primary_id, "elo", 0, b"png-data")
    assert lb_cache.get(linked_id, "elo", 0) == b"png-data"
    lb_cache.invalidate(linked_id)
    assert lb_cache.get(primary_id, "elo", 0) is None

    # lb_archive resolves to Primary's folder
    monkeypatch.chdir(tmp_path)
    os.makedirs(os.path.join("lb", f"{primary_id}_Alpha"), exist_ok=True)
    assert lb_archive.get_lb_root(linked_id) == lb_archive.get_lb_root(primary_id)

    # pending_report_players lock shared across Primary & Linked
    rcog = ReportingCog(bot=None)
    assert rcog._acquire_pending_report_lock(primary_id, {10, 20}) is True
    assert rcog._acquire_pending_report_lock(linked_id, {20, 30}) is False
    rcog._release_pending_report_lock(linked_id, {10, 20})
    assert rcog._acquire_pending_report_lock(linked_id, {20, 30}) is True


def test_local_announce_channels_isolated_and_no_zombie_resurrection(routed_env):
    primary_id, linked_id = 1001, 2002

    # Legacy settings row on Primary before migration
    with elo_db.db_connection(primary_id) as (conn, cursor):
        cursor.execute(
            "INSERT INTO settings (guild_id, league_announce_channel_ids) VALUES (?, ?)",
            (primary_id, json.dumps([7001])),
        )
        conn.commit()

    scdb.create_group(primary_id, "Alpha", 9000)
    scdb.link_guild_to_group(linked_id, primary_id)

    # Primary migrates its legacy channel once
    assert get_league_announce_channel_ids(primary_id) == [7001]
    # Linked server does NOT inherit Primary's legacy settings
    assert get_league_announce_channel_ids(linked_id) == []

    # Removing Primary's last channel must NOT resurrect 7001 from legacy settings!
    assert remove_league_announce_channel_id(primary_id, 7001) is True
    assert get_league_announce_channel_ids(primary_id) == []

    # Independent channels per physical server
    add_league_announce_channel_id(primary_id, 7002)
    add_league_announce_channel_id(linked_id, 8001)
    assert get_league_announce_channel_ids(primary_id) == [7002]
    assert get_league_announce_channel_ids(linked_id) == [8001]


def test_round6_list_all_db_paths_deduplicates_by_canonical_id(tmp_path, monkeypatch):
    """Low #12 regression: subfolder DB + stray flat <gid>.db must return only ONE path per canonical guild."""
    monkeypatch.setattr(elo_db, "DB_FOLDER", str(tmp_path))
    monkeypatch.setattr(elo_db, "_migrated_dbs", set())
    monkeypatch.setattr(scdb, "_migrated_control_dbs", set())

    gid = 444555666
    sub = tmp_path / str(gid)
    sub.mkdir()
    sub_db = sub / f"{gid}.db"
    flat_db = tmp_path / f"{gid}.db"
    sub_db.write_bytes(b"")
    flat_db.write_bytes(b"")

    paths = elo_db.list_all_db_paths()
    assert len(paths) == 1
    assert os.path.abspath(paths[0]) == os.path.abspath(str(sub_db))


def test_round8_pending_report_lock_releases_after_mid_report_unlink_or_link(routed_env):
    """High #1 regression: unlinking or linking mid-report must never strand pending_report_players lock."""
    primary_id, linked_id = 1001, 2002
    scdb.create_group(primary_id, "Alpha", 9000)
    scdb.link_guild_to_group(linked_id, primary_id)

    rcog = ReportingCog(bot=None)

    # 1. Acquire on linked secondary (locks under primary_id), then unlink before releasing
    assert rcog._acquire_pending_report_lock(linked_id, {10, 20}) is True
    assert 10 in rcog.pending_report_players.get(primary_id, set())
    scdb.unlink_guild_from_group(linked_id)
    rcog._release_pending_report_lock(linked_id, {10, 20})
    assert primary_id not in rcog.pending_report_players
    assert rcog._acquire_pending_report_lock(primary_id, {10, 20}) is True
    rcog._release_pending_report_lock(primary_id, {10, 20})

    # 2. Symmetric case: acquire while standalone (locks under linked_id), then link into primary_id
    locked_cid = scdb.resolve_canonical_guild_id(linked_id)
    assert locked_cid == linked_id
    assert rcog._acquire_pending_report_lock(linked_id, {30, 40}, canonical_id=locked_cid) is True
    scdb.link_guild_to_group(linked_id, primary_id)
    rcog._release_pending_report_lock(linked_id, {30, 40}, canonical_id=locked_cid)
    assert linked_id not in rcog.pending_report_players
    assert primary_id not in rcog.pending_report_players


def test_round8_match_ids_uses_canonical_primary_id_when_nickname_unset(routed_env):
    """Low #6 regression: -match_ids on Linked Secondary labels export with Primary ID when nickname is unset."""
    import asyncio
    from types import SimpleNamespace
    from cogs.match_ids import MatchIdsCog
    from db.match_history_db import add_match_history_row

    primary_id, linked_id = 1001, 2002
    scdb.create_group(primary_id, "Alpha", 9000)
    scdb.link_guild_to_group(linked_id, primary_id)

    with elo_db.db_connection(primary_id) as (conn, cursor):
        cursor.execute("INSERT INTO players (id, name, elo) VALUES ('10', 'Alice', 520)")
        cursor.execute("INSERT INTO players (id, name, elo) VALUES ('20', 'Bob', 480)")
        add_match_history_row(
            cursor,
            match_id=1,
            player_id=10,
            opponent_name="Bob",
            wins=3,
            losses=1,
            elo_init=500,
            elo_final=520,
            season=1,
            month=1,
        )
        conn.commit()

    sent = []

    async def _send(*args, **kwargs):
        sent.append((args, kwargs))

    ctx = SimpleNamespace(
        guild=SimpleNamespace(id=linked_id, name="Linked"),
        author=SimpleNamespace(id=1, mention="<@1>"),
        bot=SimpleNamespace(get_channel=lambda _cid: None),
        send=_send,
    )
    cog = MatchIdsCog(ctx.bot)
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(cog.match_ids.callback(cog, ctx))
    finally:
        loop.close()

    assert len(sent) == 1
    uploaded = sent[0][1]["file"]
    assert uploaded.filename == f"{primary_id}_match_ids.xlsx"



def test_round9_lb_cache_poisoning_list_paths_c_reg_and_reporting_shutdown(routed_env, monkeypatch):
    """Round 9 regressions: lb_cache cross-guild poisoning, non-numeric DB subfolder, clear_all_registrations canonical pin, ReportingCog shutdown & cancel."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from cogs.admin_elo.registration import clear_all_registrations
    from cogs.reporting import ReportingCog
    from config import YES_EMOJI
    from utils import lb_cache

    # 1. Non-numeric subfolder under databases/ is ignored by list_all_db_paths()
    backup_dir = routed_env / "backups"
    backup_dir.mkdir(exist_ok=True)
    backup_db = backup_dir / "88888_S1M1.db"
    backup_db.write_bytes(b"")
    assert all("backups" not in p for p in elo_db.list_all_db_paths())

    # 2. lb_cache: in-flight rebuild on Standalone S cannot poison Primary P after link + invalidate
    primary_id, sec_id = 1001, 2002
    with elo_db.db_connection(sec_id) as (conn, cursor):
        cursor.execute(
            "INSERT INTO players (id, name, elo, games_won, games_lost) VALUES ('10', 'SecOnly', 700, 3, 1)"
        )
        conn.commit()
    scdb.create_group(primary_id, "Alpha", 9000)

    lb_cache.invalidate_all()
    lb_cache.put(primary_id, "elo", 0, b"PRIMARY_PNG")

    async def _test_cache_race():
        import io
        import utils.rendering as rendering_mod

        ev_loop = asyncio.get_running_loop()
        rendered = asyncio.Event()

        def _fake_render(*_args, **_kwargs):
            # Simulate S getting linked & invalidated mid-render
            if not scdb.is_linked_secondary(sec_id):
                scdb.link_guild_to_group(sec_id, primary_id)
                ev_loop.call_soon_threadsafe(lb_cache.invalidate, sec_id)
            ev_loop.call_soon_threadsafe(rendered.set)
            return io.BytesIO(b"STALE_SEC_PNG")

        monkeypatch.setattr(rendering_mod, "render_leaderboard_image", _fake_render)
        lb_cache.schedule_rebuild(SimpleNamespace(), sec_id)
        task = lb_cache._rebuild_tasks.get(sec_id)
        await asyncio.wait_for(rendered.wait(), timeout=2.0)
        if task is not None:
            try:
                await task
            except asyncio.CancelledError:
                pass
        # Primary's cache must NEVER be overwritten with S's stale standalone PNG
        assert lb_cache.get(primary_id, "elo", 0) != b"STALE_SEC_PNG"

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(_test_cache_race())
    finally:
        loop.close()

    # 3. clear_all_registrations pins canonical_id so mid-cleanup unlink cannot wipe S's standalone DB
    with elo_db.db_connection(primary_id) as (conn, cursor):
        cursor.execute("INSERT INTO players (id, name, elo) VALUES ('1', 'PriPlayer', 550)")
        conn.commit()
    assert scdb.is_linked_secondary(sec_id) is True

    async def _unlink_during_strip(_bot, _gid):
        from cogs.admin_elo.registration import RoleRemovalSummary

        scdb.unlink_guild_from_group(sec_id)
        return RoleRemovalSummary(0, 0, 0)

    import cogs.admin_elo.registration as reg_mod
    monkeypatch.setattr(reg_mod, "_remove_league_roles_in_leaderboard_order", _unlink_during_strip)
    monkeypatch.setattr(reg_mod, "lb_cache_rebuild", lambda *_a, **_kw: None)

    loop = asyncio.new_event_loop()
    try:
        res = loop.run_until_complete(clear_all_registrations(SimpleNamespace(), sec_id))
    finally:
        loop.close()

    assert res.players_cleared == 1
    with elo_db.db_connection(primary_id) as (_conn, cursor):
        cursor.execute("SELECT COUNT(*) FROM players")
        assert cursor.fetchone()[0] == 0
    # S's preserved standalone DB must still have SecOnly intact!
    with elo_db.db_connection(sec_id) as (_conn, cursor):
        cursor.execute("SELECT COUNT(*) FROM players")
        assert cursor.fetchone()[0] == 1

    # 4. ReportingCog: cancel_pending_reports_for_guild releases locks immediately, and shutdown aborts pending report
    scdb.link_guild_to_group(sec_id, primary_id)
    scdb.set_server_active(sec_id, True)
    with elo_db.db_connection(primary_id) as (conn, cursor):
        cursor.execute("INSERT INTO players (id, name, elo) VALUES ('100', 'Alice', 500)")
        cursor.execute("INSERT INTO players (id, name, elo) VALUES ('200', 'Bob', 500)")
        conn.commit()

    async def _test_report_cancel_and_shutdown():
        wait_started = asyncio.Event()

        async def _blocking_wait_for(*_args, **_kwargs):
            wait_started.set()
            await asyncio.sleep(30)

        msg = SimpleNamespace(
            id=8001,
            add_reaction=AsyncMock(),
            remove_reaction=AsyncMock(),
            edit=AsyncMock(),
        )
        bot = SimpleNamespace(user=SimpleNamespace(id=1), wait_for=_blocking_wait_for)
        cog = ReportingCog(bot)
        ctx = SimpleNamespace(
            guild=SimpleNamespace(id=sec_id, name="Sec"),
            author=SimpleNamespace(id=100, mention="<@100>"),
            send=AsyncMock(return_value=msg),
        )
        class _User:
            def __init__(self, uid: int):
                self.id = uid
                self.mention = f"<@{uid}>"

        w = _User(100)
        l = _User(200)

        t = asyncio.create_task(cog._report_impl(ctx, w, "3", "1", l))
        await wait_started.wait()
        assert 100 in cog.pending_report_players.get(primary_id, set())

        cog.cancel_pending_reports_for_guild(sec_id)
        # Primary immediately acquires a new lock on player 100 BEFORE cancelled task unwinds
        assert cog._acquire_pending_report_lock(primary_id, {100, 300}, canonical_id=primary_id) is True
        try:
            await t
        except asyncio.CancelledError:
            pass
        # Unwinding cancelled secondary task must NEVER wipe Primary's live lock
        assert 100 in cog.pending_report_players.get(primary_id, set())
        assert 300 in cog.pending_report_players.get(primary_id, set())
        cog._release_pending_report_lock(primary_id, {100, 300}, canonical_id=primary_id)
        assert primary_id not in cog.pending_report_players

        # Now confirm after /shutdown -> aborted with no Elo changes
        async def _confirm_after_shutdown(*_args, **_kwargs):
            scdb.set_server_active(sec_id, False)
            return (SimpleNamespace(emoji=YES_EMOJI), w)

        reactions_seq = iter([
            (SimpleNamespace(emoji=YES_EMOJI), w),
            (SimpleNamespace(emoji=YES_EMOJI), l),
        ])

        async def _two_reactions(*_args, **_kwargs):
            res_r = next(reactions_seq)
            if res_r[1] is l:
                scdb.set_server_active(sec_id, False)
            return res_r

        scdb.set_server_active(sec_id, True)
        bot.wait_for = _two_reactions
        await cog._report_impl(ctx, w, "3", "1", l)
        assert msg.edit.await_args.kwargs["embed"].title == "Match Report Aborted"
        with elo_db.db_connection(primary_id) as (_conn, cursor):
            cursor.execute("SELECT elo FROM players WHERE id='100'")
            assert cursor.fetchone()[0] == 500

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(_test_report_cancel_and_shutdown())
    finally:
        loop.close()


def test_list_all_db_paths_skips_top_level_non_numeric_db(routed_env):
    """Top-level backup/auxiliary .db files without a numeric guild ID prefix are ignored."""
    with elo_db.db_connection(1001) as (conn, _cur):
        conn.commit()
    backup = routed_env / "QS_S6M3.db"
    backup.write_bytes(b"")

    paths = elo_db.list_all_db_paths()
    assert any("1001" in p for p in paths)
    assert all("QS_S6M3.db" not in p for p in paths)
