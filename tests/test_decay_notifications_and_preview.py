"""Scoped unit tests for decay notification routing fixes (Part A) and
private decay preview command (Part B).
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

import cogs.private.decay_preview as decay_preview
import db.elo_db as elo_db
import db.match_history_db as mh_db
import db.server_control_db as scdb
import utils.elo_decay as elo_decay
import utils.logger as logger_mod
from config import PRIVATE_GUILD_ID


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    db_root = tmp_path / "databases"
    db_root.mkdir()
    monkeypatch.setattr(elo_db, "DB_FOLDER", str(db_root))
    monkeypatch.setattr(elo_db, "_migrated_dbs", set())
    monkeypatch.setattr(scdb, "_migrated_control_dbs", set())
    monkeypatch.chdir(tmp_path)
    return tmp_path, db_root


def _create_legacy_settings_db(db_path: str, guild_id: int, decay_channel_id: int) -> None:
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE settings (guild_id INTEGER PRIMARY KEY, decay_log_channel_id INTEGER)"
        )
        conn.execute(
            "INSERT INTO settings (guild_id, decay_log_channel_id) VALUES (?, ?)",
            (guild_id, decay_channel_id),
        )
        conn.commit()
    finally:
        conn.close()


def _setup_group(primary_id: int, secondary_id: int, *, primary_active: bool = True) -> None:
    scdb.set_server_active(primary_id, primary_active)
    scdb.set_server_active(secondary_id, True)
    scdb.create_group(primary_id, "TestGroup", 12345)
    scdb.link_guild_to_group(secondary_id, primary_id)


# ---------------------------------------------------------------------------
# Part A: Physical DB discovery, routing, and error logging
# ---------------------------------------------------------------------------


def test_physical_db_decay_channel_read_and_clear_flat_and_subfolder(isolated_env):
    _tmp, db_root = isolated_env
    flat_gid = 100000000000000001
    sub_gid = 100000000000000002

    flat_path = os.path.join(str(db_root), f"{flat_gid}.db")
    sub_path = os.path.join(str(db_root), f"{sub_gid}_QS", f"{sub_gid}.db")

    _create_legacy_settings_db(flat_path, flat_gid, 555001)
    _create_legacy_settings_db(sub_path, sub_gid, 555002)

    assert scdb._read_physical_db_decay_log_channel_id(flat_gid) == 555001
    assert scdb._read_physical_db_decay_log_channel_id(sub_gid) == 555002

    scdb._clear_physical_db_decay_log_channel_id(flat_gid)
    scdb._clear_physical_db_decay_log_channel_id(sub_gid)

    assert scdb._read_physical_db_decay_log_channel_id(flat_gid) is None
    assert scdb._read_physical_db_decay_log_channel_id(sub_gid) is None


def test_post_decay_log_subfolder_primary_and_shutdown_guard(isolated_env):
    _tmp, db_root = isolated_env
    primary_id = 200000000000000001
    secondary_id = 200000000000000002

    primary_db = os.path.join(str(db_root), f"{primary_id}_Main", f"{primary_id}.db")
    _create_legacy_settings_db(primary_db, primary_id, 7001)

    _setup_group(primary_id, secondary_id, primary_active=True)
    scdb.set_local_decay_log_channel_id(secondary_id, 7002)

    ch_primary = SimpleNamespace(id=7001, send=AsyncMock())
    ch_secondary = SimpleNamespace(id=7002, send=AsyncMock())
    channels = {7001: ch_primary, 7002: ch_secondary}
    bot = SimpleNamespace(
        get_channel=lambda cid: channels.get(cid),
        fetch_channel=AsyncMock(),
    )

    primary_embed = discord.Embed(title="Primary Embed")
    secondary_embed = discord.Embed(title="Secondary Embed")

    _run(
        elo_decay.post_decay_log(
            bot, primary_id, primary_embed, secondary_embed=secondary_embed
        )
    )

    ch_primary.send.assert_awaited_once_with(embed=primary_embed)
    ch_secondary.send.assert_awaited_once_with(embed=secondary_embed)

    # When Primary is shut down, Primary must not receive decay logs.
    ch_primary.send.reset_mock()
    ch_secondary.send.reset_mock()
    scdb.set_server_active(primary_id, False)

    _run(
        elo_decay.post_decay_log(
            bot, primary_id, primary_embed, secondary_embed=secondary_embed
        )
    )

    ch_primary.send.assert_not_awaited()
    ch_secondary.send.assert_awaited_once_with(embed=secondary_embed)


def test_post_decay_log_and_purge_log_errors_via_bot_log(isolated_env, monkeypatch):
    _tmp, _db_root = isolated_env
    guild_id = 300000000000000001
    scdb.set_server_active(guild_id, True)
    scdb.set_local_decay_log_channel_id(guild_id, 8001)

    mock_bot_log = AsyncMock()
    monkeypatch.setattr(logger_mod, "bot_log", mock_bot_log)

    # 1) post_decay_log: fetch_channel raises
    bot_fetch_fail = SimpleNamespace(
        get_channel=lambda _cid: None,
        fetch_channel=AsyncMock(side_effect=RuntimeError("fetch failed")),
    )
    _run(elo_decay.post_decay_log(bot_fetch_fail, guild_id, discord.Embed(title="Test")))
    assert mock_bot_log.await_count == 1
    assert mock_bot_log.await_args.kwargs["level"] == "ERROR"

    # 2) post_decay_log: channel.send raises
    mock_bot_log.reset_mock()
    failing_channel = SimpleNamespace(
        id=8001, send=AsyncMock(side_effect=RuntimeError("send failed"))
    )
    bot_send_fail = SimpleNamespace(
        get_channel=lambda _cid: failing_channel,
        fetch_channel=AsyncMock(),
    )
    _run(elo_decay.post_decay_log(bot_send_fail, guild_id, discord.Embed(title="Test")))
    assert mock_bot_log.await_count == 1
    assert mock_bot_log.await_args.kwargs["level"] == "ERROR"

    # 3) purge_old_match_history: private log channel send failure logs ERROR
    elo_db.set_log_channel_id(PRIVATE_GUILD_ID, 8001)
    elo_db.set_max_month(guild_id, 3)
    with elo_db.db_connection(guild_id) as (conn, cursor):
        cursor.execute(
            "INSERT INTO players (id, name, elo) VALUES (?, ?, ?)",
            ("111111111111111111", "Alice", 600),
        )
        mh_db.add_match_history_row(
            cursor,
            match_id=123456,
            player_id="111111111111111111",
            opponent_name="Bob",
            wins=2,
            losses=0,
            elo_init=580,
            elo_final=600,
            season=2,
            month=1,
        )
        conn.commit()

    mock_bot_log.reset_mock()
    summary = _run(elo_decay.purge_old_match_history(bot_send_fail, guild_id, 2, 3))
    assert "Purged 1 match_history row(s)" in summary
    assert mock_bot_log.await_count == 1
    assert mock_bot_log.await_args.kwargs["level"] == "ERROR"


# ---------------------------------------------------------------------------
# Part B: Private -decay_preview command (next & last modes, read-only)
# ---------------------------------------------------------------------------


def _make_fake_channel(channel_id: int, name: str, *, can_send: bool = True):
    perms = SimpleNamespace(
        view_channel=True,
        send_messages=can_send,
        embed_links=True,
        attach_files=True,
    )
    guild = SimpleNamespace(me=object())
    return SimpleNamespace(
        id=channel_id,
        name=name,
        guild=guild,
        permissions_for=lambda _me: perms,
        send=AsyncMock(),
    )


def test_private_decay_preview_resolves_secondary_both_modes_readonly(isolated_env):
    tmp_path, db_root = isolated_env
    primary_id = 400000000000000001
    secondary_id = 400000000000000002
    player_id = "900000000000000001"

    # Seed Primary DB inside a subfolder and link Secondary.
    sub_dir = db_root / f"{primary_id}_QS"
    sub_dir.mkdir()
    sub_db = sub_dir / f"{primary_id}.db"
    sub_db.touch()

    _setup_group(primary_id, secondary_id, primary_active=True)

    elo_db.set_max_month(primary_id, 3)
    elo_db.set_season_month(primary_id, 5, 2)
    elo_db.set_nickname(primary_id, "QS")
    with elo_db.db_connection(primary_id) as (conn, cursor):
        cursor.execute(
            "INSERT INTO players (id, name, elo, games_won, games_lost, games_played_this_month) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (player_id, "Alice", 600, 10, 5, 15),
        )
        cursor.execute(
            "INSERT INTO leagues (name, min_elo, max_elo, min_kind, max_kind) VALUES (?, ?, ?, ?, ?)",
            ("Gold", 500, 599, "n", "n"),
        )
        cursor.execute(
            "INSERT INTO leagues (name, min_elo, max_elo, min_kind, max_kind) VALUES (?, ?, ?, ?, ?)",
            ("Platinum", 600, 9999, "n", "h"),
        )
        conn.commit()

    scdb.set_local_decay_log_channel_id(primary_id, 9101)
    scdb.set_local_decay_log_channel_id(secondary_id, 9102)
    scdb.add_local_announce_channel_id(primary_id, 9201)

    ch_primary = _make_fake_channel(9101, "primary-decay")
    ch_secondary = _make_fake_channel(9102, "secondary-decay")
    ch_announce = _make_fake_channel(9201, "league-news")
    ch_map = {9101: ch_primary, 9102: ch_secondary, 9201: ch_announce}

    bot = SimpleNamespace(
        get_channel=lambda cid: ch_map.get(cid),
        fetch_channel=AsyncMock(side_effect=RuntimeError("not found")),
        get_guild=lambda gid: SimpleNamespace(name=f"Guild-{gid}"),
    )
    cog = decay_preview.PrivateDecayPreviewCog(bot)

    ctx = SimpleNamespace(
        guild=SimpleNamespace(id=PRIVATE_GUILD_ID),
        send=AsyncMock(),
    )

    # Mode 1: default ("next") invoked with Secondary ID -> resolves to Primary.
    _run(cog.decay_preview.callback(cog, ctx, secondary_id))

    assert ctx.send.await_count >= 3
    for call in ctx.send.await_args_list:
        am = call.kwargs.get("allowed_mentions")
        assert am is not None and am.users is False and am.everyone is False

    # Real target channels must NEVER be sent to.
    ch_primary.send.assert_not_awaited()
    ch_secondary.send.assert_not_awaited()
    ch_announce.send.assert_not_awaited()

    report_embed = ctx.send.await_args_list[0].kwargs["embed"]
    assert str(primary_id) in report_embed.description
    assert str(secondary_id) in report_embed.description
    assert "1 registered player(s) | 1 decayed | 1 league change(s)" in report_embed.description

    all_contents = [
        (call.kwargs.get("content") or "") for call in ctx.send.await_args_list
    ]
    assert any("[Preview -> Primary #primary-decay (9101)]" in c for c in all_contents)
    assert any("[Preview -> Secondary: #secondary-decay (9102)]" in c for c in all_contents)
    assert not any("[Preview -> League announce:" in c for c in all_contents)

    primary_next_embed = ctx.send.await_args_list[1].kwargs["embed"]
    assert "1. Alice 600->550 (-50, 15 games); Platinum -> Gold" in primary_next_embed.description
    assert f"<@{player_id}>" not in primary_next_embed.description

    # Verify DB was NOT modified by dry-run preview.
    with elo_db.db_connection(primary_id) as (_conn, cursor):
        cursor.execute("SELECT elo, games_played_this_month FROM players WHERE id=?", (player_id,))
        assert cursor.fetchone() == (600, 15)
    assert elo_db.get_season_month(primary_id) == (5, 2)

    # Mode 2: "last" reconstructed from lb/<primary_id>_QS/Season 5/Month 1/.
    month_dir = tmp_path / "lb" / f"{primary_id}_QS" / "Season 5" / "Month 1"
    month_dir.mkdir(parents=True)
    (month_dir / "data.txt").write_text(
        f"Elo Leaderboard\nAlice 700 {player_id}\n", encoding="utf-8"
    )
    (month_dir / "games.txt").write_text(
        f"Games Leaderboard\nAlice 15 {player_id}\n", encoding="utf-8"
    )
    (month_dir / "w.txt").write_text(
        f"Wins Leaderboard\nAlice 10 {player_id}\n", encoding="utf-8"
    )
    (month_dir / "l.txt").write_text(
        f"Losses Leaderboard\nAlice 5 {player_id}\n", encoding="utf-8"
    )

    ctx.send.reset_mock()
    _run(cog.decay_preview.callback(cog, ctx, secondary_id, "last"))

    ch_primary.send.assert_not_awaited()
    ch_secondary.send.assert_not_awaited()
    ch_announce.send.assert_not_awaited()

    report_last = ctx.send.await_args_list[0].kwargs["embed"]
    field_names = [f.name for f in report_last.fields]
    assert "Snapshot Cross-Check" in field_names

    primary_preview_embed = ctx.send.await_args_list[1].kwargs["embed"]
    assert "Season 5, Month 1 -> Season 5, Month 2" in primary_preview_embed.description
    assert "1. Alice 700->600 (-100, 15 games)" in primary_preview_embed.description
    assert f"<@{player_id}>" not in primary_preview_embed.description

    # Unknown server ID must report an error without creating a new DB file.
    missing_id = 999999999999999999
    ctx.send.reset_mock()
    _run(cog.decay_preview.callback(cog, ctx, missing_id))
    assert elo_db.find_physical_db_path(missing_id) is None
    err_embed = ctx.send.await_args_list[0].kwargs["embed"]
    assert err_embed.title == "Database Not Found"


def test_build_decay_summary_lines_merges_league_changes(isolated_env):
    guild_id = 500000000000000009
    with elo_db.db_connection(guild_id) as (conn, cursor):
        cursor.execute(
            "INSERT INTO leagues (name, min_elo, max_elo, min_kind, max_kind) VALUES (?, ?, ?, ?, ?)",
            ("Gold", 500, 599, "n", "n"),
        )
        cursor.execute(
            "INSERT INTO leagues (name, min_elo, max_elo, min_kind, max_kind) VALUES (?, ?, ?, ?, ?)",
            ("Platinum", 600, 9999, "n", "h"),
        )
        conn.commit()

    lines = elo_decay.build_decay_summary_lines(
        [("111", 600, 550, 15), ("222", 540, 520, 15)],
        guild_id=guild_id,
        player_info={"111": ("Senko", 20), "222": ("Bob", 20)},
    )
    assert lines[0] == "1. <@111>: 600 -> 550 (-50) | Games this month: 15; Platinum -> Gold"
    assert lines[1] == "2. <@222>: 540 -> 520 (-20) | Games this month: 15"


def test_private_decay_preview_perms_and_chunk_limit(isolated_env):
    _tmp, db_root = isolated_env
    primary_id = 500000000000000001

    sub_dir = db_root / f"{primary_id}_Mig"
    sub_dir.mkdir()
    (sub_dir / f"{primary_id}.db").touch()

    scdb.set_server_active(primary_id, True)
    elo_db.set_season_month(primary_id, 3, 2)
    with elo_db.db_connection(primary_id) as (conn, cursor):
        cursor.execute(
            "INSERT INTO leagues (name, min_elo, max_elo, min_kind, max_kind) VALUES (?, ?, ?, ?, ?)",
            ("Gold", 500, 599, "n", "n"),
        )
        cursor.execute(
            "INSERT INTO leagues (name, min_elo, max_elo, min_kind, max_kind) VALUES (?, ?, ?, ?, ?)",
            ("Platinum", 600, 9999, "n", "h"),
        )
        for idx in range(70):
            cursor.execute(
                "INSERT INTO players (id, name, elo, games_won, games_lost, games_played_this_month) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (f"80000000000000{idx:04d}", f"VeryLongPlayerName_{idx:03d}", 600, 10, 5, 15),
            )
        conn.commit()

    # Primary decay channel does NOT require attach_files (decay files go to private -log only).
    scdb.set_local_decay_log_channel_id(primary_id, 9301)
    elo_db.set_log_channel_id(PRIVATE_GUILD_ID, 9501)
    no_attach_perms = SimpleNamespace(
        view_channel=True,
        send_messages=True,
        embed_links=True,
        attach_files=False,
    )
    ch_primary = SimpleNamespace(
        id=9301,
        name="primary-decay",
        guild=SimpleNamespace(me=object()),
        permissions_for=lambda _me: no_attach_perms,
        send=AsyncMock(),
    )
    ch_priv_log = SimpleNamespace(
        id=9501,
        name="private-log",
        guild=SimpleNamespace(me=object()),
        permissions_for=lambda _me: no_attach_perms,
        send=AsyncMock(),
    )
    ch_map = {9301: ch_primary, 9501: ch_priv_log}

    bot = SimpleNamespace(
        get_channel=lambda cid: ch_map.get(cid),
        fetch_channel=AsyncMock(side_effect=RuntimeError("not found")),
        get_guild=lambda gid: SimpleNamespace(name=f"Guild-{gid}"),
    )
    cog = decay_preview.PrivateDecayPreviewCog(bot)
    ctx = SimpleNamespace(
        guild=SimpleNamespace(id=PRIVATE_GUILD_ID),
        send=AsyncMock(),
    )

    _run(cog.decay_preview.callback(cog, ctx, primary_id, "next"))

    # Every preview message content must stay strictly within Discord's 2000-char limit.
    for call in ctx.send.await_args_list:
        content = call.kwargs.get("content") or ""
        assert len(content) <= 2000

    report = ctx.send.await_args_list[0].kwargs["embed"]
    fields = {f.name: f.value for f in report.fields}
    assert "MISSING PERMS" not in fields["Decay Log Channels (-decay_setup)"]
    assert "League Announce Channels (-lannounce)" not in fields
    assert "MISSING PERMS: attach_files" in fields["DB Backup & Decay Files (-log on private server)"]

    # In last mode, Primary -decay_setup also does not require attach_files.
    ctx.send.reset_mock()
    _run(cog.decay_preview.callback(cog, ctx, primary_id, "last"))
    report_last = ctx.send.await_args_list[0].kwargs["embed"]
    fields_last = {f.name: f.value for f in report_last.fields}
    assert "MISSING PERMS" not in fields_last["Decay Log Channels (-decay_setup)"]
    assert "MISSING PERMS: attach_files" in fields_last["DB Backup & Decay Files (-log on private server)"]


def test_private_decay_resend_confirms_and_posts_reconstructed_log_readonly(isolated_env, monkeypatch):
    tmp_path, db_root = isolated_env
    primary_id = 600000000000000001
    secondary_id = 600000000000000002
    player_id = "910000000000000001"

    sub_dir = db_root / f"{primary_id}_QS"
    sub_dir.mkdir()
    (sub_dir / f"{primary_id}.db").touch()

    _setup_group(primary_id, secondary_id, primary_active=True)
    elo_db.set_max_month(primary_id, 3)
    elo_db.set_season_month(primary_id, 5, 2)
    elo_db.set_nickname(primary_id, "QS")
    with elo_db.db_connection(primary_id) as (conn, cursor):
        cursor.execute(
            "INSERT INTO players (id, name, elo, games_won, games_lost, games_played_this_month) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (player_id, "Senko", 550, 10, 5, 0),
        )
        cursor.execute(
            "INSERT INTO leagues (name, min_elo, max_elo, min_kind, max_kind) VALUES (?, ?, ?, ?, ?)",
            ("Gold", 500, 599, "n", "n"),
        )
        cursor.execute(
            "INSERT INTO leagues (name, min_elo, max_elo, min_kind, max_kind) VALUES (?, ?, ?, ?, ?)",
            ("Platinum", 600, 9999, "n", "h"),
        )
        conn.commit()

    inactive_id = "910000000000000002"
    month_dir = tmp_path / "lb" / f"{primary_id}_QS" / "Season 5" / "Month 1"
    month_dir.mkdir(parents=True)
    (month_dir / "data.txt").write_text(
        f"Elo Leaderboard\nSenko 600 {player_id}\nCharlie 500 {inactive_id}\n",
        encoding="utf-8",
    )
    (month_dir / "games.txt").write_text(
        f"Games Leaderboard\nSenko 15 {player_id}\nCharlie 0 {inactive_id}\n",
        encoding="utf-8",
    )
    (month_dir / "w.txt").write_text(
        f"Wins Leaderboard\nSenko 10 {player_id}\nCharlie 0 {inactive_id}\n",
        encoding="utf-8",
    )
    (month_dir / "l.txt").write_text(
        f"Losses Leaderboard\nSenko 5 {player_id}\nCharlie 0 {inactive_id}\n",
        encoding="utf-8",
    )

    scdb.set_local_decay_log_channel_id(primary_id, 9701)
    scdb.set_local_decay_log_channel_id(secondary_id, 9702)
    ch_primary = _make_fake_channel(9701, "primary-decay")
    ch_secondary = _make_fake_channel(9702, "secondary-decay")
    ch_map = {9701: ch_primary, 9702: ch_secondary}

    author = SimpleNamespace(id=42, mention="<@42>")
    sent_message = SimpleNamespace(
        id=55555,
        add_reaction=AsyncMock(),
        edit=AsyncMock(),
    )

    async def _fake_wait_for(event, *, timeout, check):
        assert event == "reaction_add"
        assert timeout == 300.0
        # Before reaction confirms, nothing has been sent to real channels.
        ch_primary.send.assert_not_awaited()
        ch_secondary.send.assert_not_awaited()
        reaction = SimpleNamespace(
            emoji=decay_preview.YES_EMOJI,
            message=sent_message,
        )
        assert check(reaction, author) is True
        return reaction, author

    bot = SimpleNamespace(
        get_channel=lambda cid: ch_map.get(cid),
        fetch_channel=AsyncMock(side_effect=RuntimeError("not found")),
        get_guild=lambda gid: SimpleNamespace(name=f"Guild-{gid}"),
        wait_for=_fake_wait_for,
    )
    monkeypatch.setattr(decay_preview, "bot_log", AsyncMock())

    cog = decay_preview.PrivateDecayPreviewCog(bot)
    ctx = SimpleNamespace(
        guild=SimpleNamespace(id=PRIVATE_GUILD_ID),
        author=author,
        send=AsyncMock(return_value=sent_message),
    )

    _run(cog.decay_resend.callback(cog, ctx, secondary_id))

    # Plain-text preview (changed + separate inactive message) & confirmation (no embeds), each <= 2000 chars.
    assert ctx.send.await_count >= 3
    for call in ctx.send.await_args_list:
        assert "embed" not in call.kwargs
        content = call.kwargs.get("content") or ""
        assert 0 < len(content) <= 2000

    preview_msg = ctx.send.await_args_list[0].kwargs["content"]
    assert "**Content to be sent:**" in preview_msg
    assert "**Elo Decay Applied (automatic)**" in preview_msg
    assert "Elo decay has been applied automatically" in preview_msg
    assert "**Season/Month transition:** Season 5, Month 1 -> Season 5, Month 2" in preview_msg
    assert "1. Senko 600->550 (-50, 15 games); Platinum -> Gold" in preview_msg
    assert "Charlie" not in preview_msg

    inactive_msg = ctx.send.await_args_list[1].kwargs["content"]
    assert "Unchanged Players (Inactive" in inactive_msg
    assert "1. Charlie 500" in inactive_msg
    assert "unchanged - inactive" not in inactive_msg

    confirm_msg = ctx.send.await_args_list[-1].kwargs["content"]
    assert "I will send" in confirm_msg
    assert "#primary-decay (9701)" in confirm_msg
    assert "#secondary-decay (9702)" in confirm_msg
    assert f"of server **QS** (`{primary_id}`)" in confirm_msg
    assert "within 5 minutes" in confirm_msg
    sent_message.add_reaction.assert_any_await(decay_preview.YES_EMOJI)
    sent_message.add_reaction.assert_any_await(decay_preview.NO_EMOJI)

    # Changed embed + separate inactive embed posted to both Primary and Secondary.
    assert ch_primary.send.await_count == 2
    assert ch_secondary.send.await_count == 2
    pri_embed = ch_primary.send.await_args_list[0].kwargs["embed"]
    sec_embed = ch_secondary.send.await_args_list[0].kwargs["embed"]
    assert f"1. <@{player_id}>: 600 -> 550 (-50) | Games this month: 15; Platinum -> Gold" in pri_embed.description
    assert "**File export log:**" not in pri_embed.description
    assert "**File export log:**" not in sec_embed.description
    assert "File export log" not in preview_msg

    pri_inactive_embed = ch_primary.send.await_args_list[1].kwargs["embed"]
    sec_inactive_embed = ch_secondary.send.await_args_list[1].kwargs["embed"]
    assert pri_inactive_embed.title == "Unchanged Players (Inactive)"
    assert f"1. <@{inactive_id}>: 500" in pri_inactive_embed.description
    assert "unchanged - inactive" not in pri_inactive_embed.description
    assert sec_inactive_embed.title == "Unchanged Players (Inactive)"

    # Verify DB was NOT modified.
    with elo_db.db_connection(primary_id) as (_conn, cursor):
        cursor.execute("SELECT elo FROM players WHERE id=?", (player_id,))
        assert cursor.fetchone()[0] == 550
    assert elo_db.get_season_month(primary_id) == (5, 2)
