"""Tests for unified @mention / Discord ID admin commands (setters & registration)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from cogs import registration as reg_mod
from cogs.admin_elo import setters as setters_mod
from db import elo_db as db
from utils.command_registry import lookup_command_help
from utils.guards import parse_user_id


def _run(coro):
    """Reuse a synchronous test loop so later test modules still have a current loop."""
    try:
        loop = asyncio.get_event_loop()
        if loop.is_closed():
            raise RuntimeError("closed")
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    return loop.run_until_complete(coro)


@pytest.mark.parametrize(
    "raw, expected",
    [
        (123456789012345678, 123456789012345678),
        ("123456789012345678", 123456789012345678),
        ("  123456789012345678  ", 123456789012345678),
        ("<@123456789012345678>", 123456789012345678),
        ("<@!123456789012345678>", 123456789012345678),
        (SimpleNamespace(id=999), 999),
        ("not-a-user", None),
        ("<#123456789012345678>", None),
        ("", None),
        (True, None),
        (0, None),
    ],
)
def test_parse_user_id(raw, expected):
    assert parse_user_id(raw) == expected


@pytest.mark.parametrize(
    "alias, canonical",
    [
        ("set_eid", "set_e"),
        ("set_wid", "set_w"),
        ("set_lid", "set_l"),
        ("set_gid", "set_g"),
        ("register_oid", "register_o"),
        ("rename_oid", "rename_o"),
    ],
)
def test_legacy_id_aliases_resolve_in_command_registry(alias, canonical):
    entry = lookup_command_help(alias)
    assert entry is not None
    assert entry.name == canonical


@pytest.fixture
def guild_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_FOLDER", str(tmp_path))
    gid = 777777777777777777
    with db.db_connection(gid) as (conn, _cursor):
        conn.commit()
    return gid


def test_register_o_accepts_mention_and_discord_id(guild_db):
    sent = []

    async def fake_send(*, embed):
        sent.append(embed)

    async def fake_fetch_user(uid):
        return SimpleNamespace(id=uid, mention=f"<@{uid}>")

    bot = SimpleNamespace(fetch_user=fake_fetch_user)
    cog = reg_mod.RegistrationCog(bot)
    ctx = SimpleNamespace(
        guild=SimpleNamespace(id=guild_db, get_member=lambda _uid: None),
        author=SimpleNamespace(id=1, roles=[SimpleNamespace(name="Elo Bot Manager")]),
        send=fake_send,
    )

    _run(cog.register_o.callback(cog, ctx, "<@111111111111111111>", name="Alpha"))
    assert sent[-1].title == "Player Registered"

    _run(cog.register_o.callback(cog, ctx, "222222222222222222", name="Beta"))
    assert sent[-1].title == "Player Registered"

    with db.db_connection(guild_db) as (_conn, cursor):
        cursor.execute("SELECT id, name FROM players ORDER BY id")
        assert cursor.fetchall() == [
            ("111111111111111111", "Alpha"),
            ("222222222222222222", "Beta"),
        ]


def test_setters_resolve_both_mention_and_id(guild_db):
    with db.db_connection(guild_db) as (conn, cursor):
        cursor.execute(
            "INSERT INTO players (id, name, elo, games_won, games_lost) VALUES (?, ?, ?, ?, ?)",
            ("333333333333333333", "Gamma", 500, 4, 2),
        )
        conn.commit()

    sent = []

    async def fake_send(*, embed):
        sent.append(embed)

    cog = setters_mod.AdminEloSettersCog(SimpleNamespace())
    ctx = SimpleNamespace(guild=SimpleNamespace(id=guild_db), send=fake_send)

    by_mention = _run(cog._resolve_registered_player(ctx, "<@!333333333333333333>"))
    by_id = _run(cog._resolve_registered_player(ctx, "333333333333333333"))
    assert by_mention == (333333333333333333, "Gamma", 4, 2)
    assert by_id == (333333333333333333, "Gamma", 4, 2)

    invalid = _run(cog._resolve_registered_player(ctx, "invalid"))
    assert invalid is None
    assert sent[-1].title == "Invalid Player"
