"""Tests for guild-scoping on admin/view commands (-nickname, -counting, -set_id, -sum_lb, -ladmin, -leagues)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from cogs.admin_elo import nickname as nickname_mod
from cogs import admin_import as admin_import_mod
from cogs import counting as counting_mod
from cogs.roles import view as roles_view_mod
from utils import private_guard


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


def _make_ctx(guild_id: int, *, bot=None, is_admin_role: bool = True):
    sent = []

    async def fake_send(*args, **kwargs):
        sent.append((args, kwargs))
        return SimpleNamespace(delete=lambda **_kw: asyncio.sleep(0))

    roles = [SimpleNamespace(name="Elo Bot Manager")] if is_admin_role else []
    ctx = SimpleNamespace(
        guild=SimpleNamespace(id=guild_id, name=f"Guild {guild_id}", roles=[], text_channels=[]),
        author=SimpleNamespace(id=42, mention="<@42>", roles=roles),
        bot=bot or SimpleNamespace(get_guild=lambda _gid: None),
        send=fake_send,
    )
    return ctx, sent


def test_can_target_guild_rules(monkeypatch):
    monkeypatch.setattr(private_guard, "get_dev_mode", lambda _gid: False)
    regular = SimpleNamespace(id=111111111111111111)
    private = SimpleNamespace(id=private_guard.PRIVATE_GUILD_ID)

    assert private_guard.can_target_guild(regular, 111111111111111111) is True
    assert private_guard.can_target_guild(regular, 222222222222222222) is False
    assert private_guard.can_target_guild(private, 222222222222222222) is True
    assert private_guard.can_target_guild(None, 111111111111111111) is False


def test_nickname_sets_own_guild_without_server_id(monkeypatch):
    monkeypatch.setattr(private_guard, "get_dev_mode", lambda _gid: False)
    saved = {}
    monkeypatch.setattr(nickname_mod, "get_nickname", lambda gid: saved.get(gid))
    monkeypatch.setattr(nickname_mod, "set_nickname", lambda gid, name: saved.__setitem__(gid, name))

    async def fake_log(*_a, **_kw):
        return None

    monkeypatch.setattr(nickname_mod, "bot_log", fake_log)

    cog = nickname_mod.AdminEloNicknameCog(SimpleNamespace(get_guild=lambda _g: None))
    ctx, sent = _make_ctx(111111111111111111, bot=cog.bot)

    _run(cog.nickname.callback(cog, ctx, args="MyServer"))
    assert saved[111111111111111111] == "MyServer"
    assert sent[-1][1]["embed"].title == "Nickname Set"


def test_nickname_blocks_other_guild_from_regular_server(monkeypatch):
    monkeypatch.setattr(private_guard, "get_dev_mode", lambda _gid: False)
    saved = {}
    monkeypatch.setattr(nickname_mod, "set_nickname", lambda gid, name: saved.__setitem__(gid, name))

    cog = nickname_mod.AdminEloNicknameCog(SimpleNamespace(get_guild=lambda _g: None))
    ctx, sent = _make_ctx(111111111111111111, bot=cog.bot)

    _run(cog.nickname.callback(cog, ctx, args="222222222222222222 Hacked"))
    assert 222222222222222222 not in saved
    assert sent[-1][1]["embed"].title == "Permission Denied"


def test_nickname_allows_other_guild_from_private_guild(monkeypatch):
    monkeypatch.setattr(private_guard, "get_dev_mode", lambda _gid: False)
    saved = {}
    monkeypatch.setattr(nickname_mod, "get_nickname", lambda gid: saved.get(gid))
    monkeypatch.setattr(nickname_mod, "set_nickname", lambda gid, name: saved.__setitem__(gid, name))

    async def fake_log(*_a, **_kw):
        return None

    monkeypatch.setattr(nickname_mod, "bot_log", fake_log)

    cog = nickname_mod.AdminEloNicknameCog(SimpleNamespace(get_guild=lambda _g: None))
    ctx, sent = _make_ctx(private_guard.PRIVATE_GUILD_ID, bot=cog.bot)

    _run(cog.nickname.callback(cog, ctx, args="222222222222222222 PartnerSrv"))
    assert saved[222222222222222222] == "PartnerSrv"
    assert sent[-1][1]["embed"].title == "Nickname Set"


def test_counting_blocks_other_guild_from_regular_server(monkeypatch):
    monkeypatch.setattr(private_guard, "get_dev_mode", lambda _gid: False)
    cog = counting_mod.Counting(SimpleNamespace(get_guild=lambda _g: None))
    ctx, sent = _make_ctx(111111111111111111, bot=cog.bot)

    _run(cog.counting_command.callback(cog, ctx, "222222222222222222", "counting", "enable"))
    assert sent[-1][1]["embed"].title == "Permission Denied"


def test_set_id_and_sum_lb_block_other_guild_from_regular_server(monkeypatch):
    monkeypatch.setattr(private_guard, "get_dev_mode", lambda _gid: False)
    cog = admin_import_mod.AdminImportCog(SimpleNamespace())
    ctx, sent = _make_ctx(111111111111111111)

    _run(cog.set_id.callback(cog, ctx, "222222222222222222"))
    assert sent[-1][1]["embed"].title == "Permission Denied"

    _run(cog.sum_lb.callback(cog, ctx, "222222222222222222", "S2"))
    assert sent[-1][1]["embed"].title == "Permission Denied"


def test_leagues_and_ladmin_block_other_guild_from_regular_server(monkeypatch):
    monkeypatch.setattr(private_guard, "get_dev_mode", lambda _gid: False)
    cog = roles_view_mod.RolesViewCog(SimpleNamespace(get_guild=lambda _g: None))
    ctx, sent = _make_ctx(111111111111111111, bot=cog.bot)

    _run(cog.leagues.callback(cog, ctx, league_query="222222222222222222"))
    assert sent[-1][1]["embed"].title == "Permission Denied"

    _run(cog.ladmin.callback(cog, ctx, args="222222222222222222"))
    assert sent[-1][1]["embed"].title == "Permission Denied"
